"""numpy and pandas in the `python` program give native answers: their files round-trip, their
linear algebra runs on the set's OpenBLAS and fails as native numpy on OpenBLAS fails, the
floating-point signals numpy raises itself reach `np.errstate`, and what the sandbox lacks (a
memory map, a second thread) fails by name instead of giving a wrong answer.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests_wasiverse._fixtures import REPO_ROOT, _wasiverse_test_env, artifacts_ready
from tests_wasiverse._python_program_cases import describe, printed, python, python_json

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


PANDAS_ZSTD = """
import io, os
import pandas as pd
from compression import zstd
os.makedirs("/work")
os.chdir("/work")
df = pd.DataFrame({"city": ["Oslo", "Lima", "Pune"] * 40, "sales": range(120),
                   "price": [1.5, 2.25, 3.125] * 40})
text = df.to_csv()
def back(*args, **kw):
    return pd.read_csv(*args, index_col=0, **kw).equals(df)
def refused(call, word):
    try:
        call()
    except TypeError as e:
        return word in str(e)
    return False
df.to_csv("frame.csv.bin", compression="zstd")
with zstd.open("frame.csv.bin", "rt") as f:
    print("named", f.read() == text, back("frame.csv.bin", compression="zstd"))
df.to_csv("frame.csv.zst")
with zstd.open("frame.csv.zst", "rt") as f:
    print("inferred", f.read() == text, back("frame.csv.zst"))
buf = io.BytesIO()
df.to_csv(buf, compression="zstd")
print("buffer", zstd.decompress(buf.getvalue()).decode() == text,
      back(io.BytesIO(buf.getvalue()), compression="zstd"))
df.to_pickle("frame.pkl", compression="zstd")
print("pickle", pd.read_pickle("frame.pkl", compression="zstd").equals(df))
df.to_csv("level.zst", compression={"method": "zstd", "level": 19})
with open("level.zst", "rb") as f:
    print("level", zstd.decompress(f.read()).decode() == text)
print("threads", refused(
    lambda: df.to_csv("t.zst", compression={"method": "zstd", "threads": 2}), "threads"))
print("level on read", refused(
    lambda: pd.read_csv("frame.csv.zst", compression={"method": "zstd", "level": 3}), "level"))
"""


def test_pandas_reads_and_writes_zstd_through_the_standard_library(artifacts_ready: Path) -> None:
    """pandas' `compression="zstd"` uses the standard library's `compression.zstd`, as the set has
    no python-zstandard: a written file is a zstd frame, read back by name, by suffix and from a
    buffer; a pickle round-trips; `level` is passed on; and an option the standard library does not
    take raises TypeError naming it."""
    want = (
        "named True True\n"
        "inferred True True\n"
        "buffer True True\n"
        "pickle True\n"
        "level True\n"
        "threads True\n"
        "level on read True\n"
    )
    assert printed(python(PANDAS_ZSTD, root=True)) == want


SQLITE_LOCK = """
import os, sqlite3
db = "/work/t.db"
os.makedirs("/work")
a = sqlite3.connect(db, isolation_level=None)
a.execute("create table t(x)")
a.executemany("insert into t values (?)", [(i,) for i in range(10)])

def probe(label):
    b = sqlite3.connect(db, timeout=0, isolation_level=None)
    try:
        got = b.execute("select count(*) from t").fetchone()[0]
        b.execute("insert into t values (-1)")
    except sqlite3.OperationalError as e:
        got = str(e)
    b.close()
    print(label, os.path.isdir(db + ".lock"), got)

a.execute("begin immediate")
a.execute("insert into t values (99)")
probe("write")
a.execute("commit")
cur = a.execute("select x from t")
cur.fetchone()
probe("select")
cur.close()
probe("closed")
print("first", a.execute("select count(*) from t").fetchone()[0])
a.close()
probe("after")
"""


def test_sqlite_holds_a_lock_while_it_writes(artifacts_ready: Path) -> None:
    """SQLite locks a database with a `<db>.lock` folder beside it, held while a connection writes
    or has a statement open; a second connection then gets "database is locked", and writes once
    the first lets go."""
    want = (
        "write True database is locked\n"
        "select True database is locked\n"
        "closed False 11\n"
        "first 12\n"
        "after False 12\n"
    )
    assert printed(python(SQLITE_LOCK, root=True)) == want


def test_a_long_double_parses(artifacts_ready: Path) -> None:
    code = (
        "import numpy as np\n"
        "x = np.longdouble('0.1')\n"
        "print(np.finfo(np.longdouble).bits, x > 0, str(np.longdouble(1) / 3)[:8])\n"
    )
    assert printed(python(code)) == "128 True 0.333333\n"


def test_gzip_and_a_deflated_zip_round_trip(artifacts_ready: Path) -> None:
    code = (
        "import gzip, io, zipfile\n"
        "data = b'wasiverse ' * 1000\n"
        "assert gzip.decompress(gzip.compress(data)) == data\n"
        "buf = io.BytesIO()\n"
        "with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:\n"
        "    z.writestr('a.txt', data)\n"
        "with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as z:\n"
        "    assert z.read('a.txt') == data\n"
        "print('ok')\n"
    )
    assert printed(python(code)) == "ok\n"


# A CSV of 5.5 MB, made in the program so nothing large is staged. pandas reads a file of 5 MB or
# more on several threads over a memory map when it counts more than one CPU; the program counts
# one, so the default read is serial, and asking for threads meets the missing memory map.
BIG_CSV = """\
import os
import pandas as pd
path = "/big.csv"
with open(path, "w") as f:
    f.write("a,b,c\\n")
    f.write("1234567,0.25,abcdefgh\\n" * 250_000)
print(os.path.getsize(path) >= 5 * 1024 * 1024, len(pd.read_csv(path)))
pd.set_option("mode.max_threads", 2)
try:
    pd.read_csv(path)
except OSError as e:
    print("OSError", e)
else:
    print("read")
"""


def test_a_large_csv_is_read_serially(artifacts_ready: Path, tmp_path: Path) -> None:
    """`read_csv` of a file past pandas' parallel threshold returns every row; with
    `mode.max_threads` above 1 pandas maps the file and raises OSError naming mmap."""
    done = python(BIG_CSV, root=tmp_path)
    assert printed(done).splitlines() == [
        "True 250000",
        "OSError mmap is unavailable on wasm32-wasi",
    ], describe(done)


def test_numpys_default_integer_is_the_width_the_pages_state(artifacts_ready: Path) -> None:
    """numpy's default integer is 32 bits wide, as wasiverse's pages tell a user to expect."""
    bits = printed(python("import numpy as np; print(np.dtype(np.int_).itemsize * 8)")).strip()
    page = (REPO_ROOT / "docs" / "wasiverse" / "python-packages.md").read_text("utf-8")
    stated = re.findall(r"NumPy's default integer is (\d+)-bit", page)
    assert stated and set(stated) == {bits}, (bits, stated)


CPP_THROW = """
import numpy as np
try:
    np.fft.fft(np.zeros(12_000_001))
except MemoryError as e:
    print("caught", repr(e))
print(np.allclose(np.fft.fft(np.ones(4)), [4, 0, 0, 0]))
"""


def test_a_cpp_exception_reaches_python(artifacts_ready: Path) -> None:
    """A C++ `throw` inside numpy (pocketfft's allocation, under a memory limit) becomes a Python
    MemoryError and the program goes on: a bare `MemoryError()`, C++'s `std::bad_alloc`, where
    numpy's own allocation error would name a shape."""
    done = python(CPP_THROW, max_memory_bytes=560 << 20, max_fuel=50 * 10**9)
    assert printed(done) == "caught MemoryError()\nTrue\n"


NPY = """
import io, os
import numpy as np
os.makedirs("/npy")

def same(a, b):
    return (a.dtype, a.shape, a.tolist(), a.flags.f_contiguous) == (
        b.dtype, b.shape, b.tolist(), b.flags.f_contiguous)

cases = {
    "plain": np.arange(12, dtype=np.int32).reshape(3, 4),
    "record": np.array([(1, 2.5), (3, 4.5)], dtype=[("a", "<i4"), ("b", "<f8")]),
    "0-d": np.array(7.0),
    "fortran": np.asfortranarray(np.arange(6.0).reshape(2, 3)),
    "large": np.arange(40_000, dtype=np.float64),
    "empty": np.zeros((0, 3), dtype=np.int16),
}
for name, a in cases.items():
    try:
        np.save(f"/npy/{name}.npy", a)
        print(name, same(np.load(f"/npy/{name}.npy"), a))
    except OSError as e:
        print(name, "OSError", e.errno)
try:
    obj = np.array([{"k": 1}, [2, 3], "s"], dtype=object)
    np.save("/npy/object.npy", obj, allow_pickle=True)
    print("object", np.load("/npy/object.npy", allow_pickle=True).tolist() == obj.tolist())
except OSError as e:
    print("object", "OSError", e.errno)
try:
    with open("/npy/two.npy", "wb") as f:
        np.save(f, cases["plain"])
        np.save(f, cases["large"])
    with open("/npy/two.npy", "rb") as f:
        print("two", same(np.load(f), cases["plain"]) and same(np.load(f), cases["large"]))
except OSError as e:
    print("two", "OSError", e.errno)
np.savez("/npy/z.npz", x=cases["plain"], y=cases["record"])
with np.load("/npy/z.npz") as z:
    print("npz", same(z["x"], cases["plain"]) and same(z["y"], cases["record"]))
try:
    np.save("/npy/masked.npy", np.ma.masked_array([1, 2, 3], mask=[False, True, False]))
    back = np.load("/npy/masked.npy")
    print("masked", "saved", back, type(back).__name__)
except Exception as e:
    print("masked", type(e).__name__, e)
np.save("/npy/short.npy", cases["plain"])
with open("/npy/short.npy", "r+b") as f:
    f.truncate(os.path.getsize("/npy/short.npy") - 1)
try:
    np.load("/npy/short.npy")
    print("truncated", "loaded")
except Exception as e:
    print("truncated", type(e).__name__)
"""


def test_npy_files_round_trip(artifacts_ready: Path) -> None:
    """`np.save` and `np.load` of real files round-trip every kind of array (numpy's `tofile` and
    `fromfile` natively need `os.dup`, which WASI lacks); a masked array raises native's
    NotImplementedError; a truncated file raises ValueError, native's type."""
    names = ["plain", "record", "0-d", "fortran", "large", "empty", "object", "two", "npz"]
    want = "".join(f"{n} True\n" for n in names)
    want += "masked NotImplementedError MaskedArray.tofile() not implemented yet.\n"
    want += "truncated ValueError\n"
    assert printed(python(NPY, root=True)) == want


# The ctypes stand-in names and sizes wasm32's C types, gives numpy the dtype it gives a real one,
# and refuses every foreign call: nothing has an address and nothing is called.
CTYPES = """
import json, sysconfig
bad = []

def step(label, run, want=True):
    try:
        got = run()
    except Exception as e:
        bad.append(f"{label}: {type(e).__name__}: {e}")
    else:
        if got != want:
            bad.append(f"{label}: {got!r}, want {want!r}")

def refused(label, run):
    try:
        run()
    except OSError as e:
        if str(e) != "ctypes is unavailable on wasm32-wasi":
            bad.append(f"{label}: OSError {e}")
    except Exception as e:
        bad.append(f"{label}: {type(e).__name__}: {e}")
    else:
        bad.append(f"{label}: no error")

def clipboard():
    import pandas.io.clipboard
    return True

def sympys():
    from ctypes import c_long, sizeof
    return sizeof(c_long) > 0

import numpy as np, pandas as pd
import ctypes
step("import pandas.io.clipboard", clipboard)
step("sympy's names", sympys)
for bits in (8, 16, 32, 64):
    for name in (f"c_int{bits}", f"c_uint{bits}"):
        step(name, lambda name=name: ctypes.sizeof(getattr(ctypes, name)) * 8, bits)

def declare():
    class Info(ctypes.Structure):
        _fields_ = [("name", ctypes.c_char * 16), ("p", ctypes.c_void_p), ("s", ctypes.c_char_p)]
    return Info

step("threadpoolctl's names", lambda: isinstance(ctypes.DEFAULT_MODE, int) and bool(declare()))
def find_library():
    from ctypes.util import find_library
    return find_library("c")

step("find_library", find_library, None)
sizes = (
    ("SIZEOF__BOOL", "c_bool"), ("SIZEOF_SHORT", "c_short"), ("SIZEOF_INT", "c_int"),
    ("SIZEOF_LONG", "c_long"), ("SIZEOF_LONG_LONG", "c_longlong"), ("SIZEOF_SIZE_T", "c_size_t"),
    ("SIZEOF_VOID_P", "c_char_p"), ("SIZEOF_VOID_P", "c_wchar_p"), ("SIZEOF_VOID_P", "c_void_p"),
    ("SIZEOF_WCHAR_T", "c_wchar"), ("SIZEOF_FLOAT", "c_float"), ("SIZEOF_DOUBLE", "c_double"),
    ("SIZEOF_LONG_DOUBLE", "c_longdouble"), ("SIZEOF_TIME_T", "c_time_t"),
)
for key, name in sizes:
    want = sysconfig.get_config_var(key)
    step(f"sizeof({name})", lambda name=name: ctypes.sizeof(getattr(ctypes, name)), want)
step(
    "sizeof(POINTER(c_int))",
    lambda: ctypes.sizeof(ctypes.POINTER(ctypes.c_int)),
    sysconfig.get_config_var("SIZEOF_VOID_P"),
)
step("sizeof(c_char * 16)", lambda: ctypes.sizeof(ctypes.c_char * 16), 16)
step("c_int is c_long", lambda: ctypes.c_int is ctypes.c_long)
step("c_int32 is c_long", lambda: ctypes.c_int32 is ctypes.c_long)
step("dtype(c_double)", lambda: np.dtype(ctypes.c_double) == np.float64)
step("dtype(c_long)", lambda: np.dtype(ctypes.c_long) == np.int32)
step("dtype(c_int32 be)", lambda: np.dtype(ctypes.c_int32.__ctype_be__) == np.dtype(">i4"))
step("as_ctypes_type", lambda: np.ctypeslib.as_ctypes_type(np.int32) is ctypes.c_long)
step("hasattr(np, 'ctypeslib')", lambda: hasattr(np, "ctypeslib"))

# Introspection with numpy loaded: help() and np.info read every base.
import io, pydoc

def helped(thing):
    out = io.StringIO()
    pydoc.Helper(output=out).help(thing)
    return "ctypes" in out.getvalue()

def info(thing):
    out = io.StringIO()
    np.info(thing, output=out)
    return bool(out.getvalue())

step("help(ctypes)", lambda: helped(ctypes))
step("pydoc.render_doc(ctypes.c_int)", lambda: "c_long" in pydoc.render_doc(ctypes.c_int))
step("pydoc.render_doc(numpy.ctypeslib)", lambda: "ctypeslib" in pydoc.render_doc(np.ctypeslib))
step("np.info(ctypes.c_int)", lambda: info(ctypes.c_int))
frame = pd.DataFrame({"a": [1, 2, 3]})
arr = np.arange(3)
step("ndarray.ctypes.data", lambda: arr.ctypes.data == arr.__array_interface__["data"][0])
step("c_int(1)", lambda: ctypes.c_int(1).value, 1)
step("c_ulong(-1)", lambda: ctypes.c_ulong(-1).value, 2**32 - 1)
refused("data_as(POINTER(c_double))", lambda: arr.ctypes.data_as(ctypes.POINTER(ctypes.c_double)))
refused("ndarray.ctypes.shape", lambda: arr.ctypes.shape)
refused("from_dataframe", lambda: pd.api.interchange.from_dataframe(frame.__dataframe__()))
refused("CDLL(None)", lambda: ctypes.CDLL(None))
refused("c_char_p(b'x')", lambda: ctypes.c_char_p(b"x"))
refused("Structure()", lambda: declare()())
refused("byref", lambda: ctypes.byref(None))
refused("byref(c_int(1))", lambda: ctypes.byref(ctypes.c_int(1)))
refused("addressof(c_void_p(8))", lambda: ctypes.addressof(ctypes.c_void_p(8)))
refused("from_buffer", lambda: ctypes.c_int.from_buffer(b""))
refused("dtype(Structure)", lambda: np.dtype(declare()))
refused("WinError", lambda: ctypes.WinError())
try:
    import ctypes.wintypes
    bad.append("ctypes.wintypes imported")
except ImportError:
    pass
print(json.dumps(bad))
"""


def test_the_ctypes_stand_in_names_what_packages_import(artifacts_ready: Path) -> None:
    """The ctypes names sympy, threadpoolctl and pandas' clipboard import resolve; each C type's
    size is the program's own; numpy's dtype of a C type is numpy's own; a numeric value and a
    `c_void_p` are held, so `ndarray.ctypes.data` is the array's address; and every call that
    would reach C raises OSError."""
    assert python_json(CTYPES) == []


SINGULAR = """
import numpy as np

S = np.array([[1.0, 2.0], [2.0, 4.0]])  # singular: LU's second pivot is exactly 0
N = np.array([[1.0, 2.0], [2.0, 1.0]])  # symmetric, not positive definite


def case(name, fn):
    try:
        fn()
        print(name, "returned")
    except np.linalg.LinAlgError as e:
        print(name, "LinAlgError", e)


case("inv", lambda: np.linalg.inv(S))
case("inv float32", lambda: np.linalg.inv(S.astype(np.float32)))
case("inv complex128", lambda: np.linalg.inv(S.astype(np.complex128)))
case("inv stacked", lambda: np.linalg.inv(np.stack([np.eye(2), S])))
case("solve", lambda: np.linalg.solve(S, np.array([1.0, 1.0])))
case("solve matrix", lambda: np.linalg.solve(S, np.eye(2)))
case("tensorinv", lambda: np.linalg.tensorinv(S, ind=1))
case("tensorsolve", lambda: np.linalg.tensorsolve(S, np.array([1.0, 1.0])))
case("matrix_power -1", lambda: np.linalg.matrix_power(S, -1))
case("cholesky", lambda: np.linalg.cholesky(N))
case("cholesky upper", lambda: np.linalg.cholesky(N, upper=True))
with np.errstate(all="ignore"):
    case("inv under errstate ignore", lambda: np.linalg.inv(S))
print("det", np.linalg.det(S))
print("slogdet", *np.linalg.slogdet(S))
print("inv regular", np.linalg.inv(np.array([[2.0, 1.0], [1.0, 1.0]])).tolist())
print("errstate after", np.geterr())
"""

SINGULAR_NATIVE = """\
inv LinAlgError Singular matrix
inv float32 LinAlgError Singular matrix
inv complex128 LinAlgError Singular matrix
inv stacked LinAlgError Singular matrix
solve LinAlgError Singular matrix
solve matrix LinAlgError Singular matrix
tensorinv LinAlgError Singular matrix
tensorsolve LinAlgError Singular matrix
matrix_power -1 LinAlgError Singular matrix
cholesky LinAlgError Matrix is not positive definite
cholesky upper LinAlgError Matrix is not positive definite
inv under errstate ignore LinAlgError Singular matrix
det 0.0
slogdet 0.0 -inf
inv regular [[1.0, -1.0], [-1.0, 2.0]]
errstate after {'divide': 'warn', 'over': 'warn', 'under': 'ignore', 'invalid': 'warn'}
"""


def _quiet(code: str) -> str:
    """What a program printed, with nothing writable and nothing on stderr."""
    done = python(code)
    out = printed(done)
    assert done.stderr == b"", describe(done)
    return out


def test_a_singular_matrix_raises_linalgerror(artifacts_ready: Path) -> None:
    """numpy.linalg raises LinAlgError for an exactly singular matrix and for one that is not
    positive definite, as natively; the last four lines are controls."""
    assert _quiet(SINGULAR) == SINGULAR_NATIVE


SIGNAL_CASE = """
import warnings

import numpy as np


def case(name, fn):
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        try:
            fn()
            got = "returned"
        except FloatingPointError as e:
            got = f"FloatingPointError {e}"
    said = [f"{x.category.__name__} {x.message}" for x in w]
    print(name, got, *(["warns", *said] if said else ["silent"]))

"""

OWN_SIGNALS = (
    SIGNAL_CASE
    + """
i64 = np.array([1, 2], dtype=np.int64)
case("int floor_divide by 0", lambda: i64 // 0)
case("int remainder by 0", lambda: i64 % 0)
case("int divmod by 0", lambda: np.divmod(i64, 0))
case("int32 min floor_divide -1", lambda: np.array([-(2**31)], dtype=np.int32) // -1)
case("timedelta floor_divide 0", lambda: np.array([10], dtype="m8[s]") // np.timedelta64(0, "s"))
case("float64 to float16 overflow", lambda: np.array([1e6]).astype(np.float16))
case("int scalar floor_divide 0", lambda: np.int64(1) // np.int64(0))
case("int8 scalar add overflow", lambda: np.int8(127) + np.int8(1))
with np.errstate(divide="raise"):
    case("int floor_divide by 0 under raise", lambda: i64 // 0)
with np.errstate(over="raise"):
    case("float16 overflow under raise", lambda: np.array([1e6]).astype(np.float16))
with np.errstate(divide="ignore"):
    case("int floor_divide by 0 under ignore", lambda: i64 // 0)
"""
)

OWN_SIGNALS_NATIVE = "".join(
    line + "\n"
    for line in (
        "int floor_divide by 0 returned warns RuntimeWarning divide by zero encountered in"
        " floor_divide",
        "int remainder by 0 returned warns RuntimeWarning divide by zero encountered in remainder",
        "int divmod by 0 returned warns RuntimeWarning divide by zero encountered in divmod",
        "int32 min floor_divide -1 returned warns RuntimeWarning overflow encountered in"
        " floor_divide",
        "timedelta floor_divide 0 returned warns RuntimeWarning divide by zero encountered in"
        " floor_divide",
        "float64 to float16 overflow returned warns RuntimeWarning overflow encountered in cast",
        "int scalar floor_divide 0 returned warns RuntimeWarning divide by zero encountered in"
        " scalar floor_divide",
        "int8 scalar add overflow returned warns RuntimeWarning overflow encountered in scalar add",
        "int floor_divide by 0 under raise FloatingPointError divide by zero encountered in"
        " floor_divide silent",
        "float16 overflow under raise FloatingPointError overflow encountered in cast silent",
        "int floor_divide by 0 under ignore returned silent",
    )
)


def test_numpys_own_floating_point_signals_reach_errstate(artifacts_ready: Path) -> None:
    """The signals numpy raises itself, in software, warn or raise under `np.errstate` as
    natively: integer division by zero, overflow in division, timedelta division by zero and
    float16 overflow. The scalar lines are controls."""
    assert _quiet(OWN_SIGNALS) == OWN_SIGNALS_NATIVE


HARDWARE_SIGNALS = (
    SIGNAL_CASE
    + """
one = np.array([1.0])
case("float divide by 0", lambda: one / 0.0)
case("float floor_divide by 0", lambda: one // 0.0)
case("log 0", lambda: np.log(np.array([0.0])))
case("sqrt -1", lambda: np.sqrt(np.array([-1.0])))
case("exp 1000", lambda: np.exp(np.array([1000.0])))
case("nan to int64", lambda: np.array([np.nan]).astype(np.int64))
case("float scalar divide by 0", lambda: np.float64(1.0) / np.float64(0.0))
with np.errstate(all="raise"):
    case("float divide by 0 under raise", lambda: one / 0.0)
"""
)

HARDWARE_SIGNALS_PROGRAM = """\
float divide by 0 returned silent
float floor_divide by 0 returned silent
log 0 returned silent
sqrt -1 returned silent
exp 1000 returned silent
nan to int64 returned silent
float scalar divide by 0 returned silent
float divide by 0 under raise returned silent
"""


def test_floating_point_signals_only_hardware_raises_stay_silent(artifacts_ready: Path) -> None:
    """WebAssembly has no floating-point status flags, so what only the hardware would signal
    gives native's values with no warning, and `errstate(all="raise")` does not raise; natively
    every line warns. A toolchain with real flags would turn this red."""
    assert _quiet(HARDWARE_SIGNALS) == HARDWARE_SIGNALS_PROGRAM


OPENBLAS_CONFIG = """
import numpy as np
import scipy
from numpy.linalg import lapack_lite

nd = np.show_config(mode="dicts")["Build Dependencies"]
sd = scipy.show_config(mode="dicts")["Build Dependencies"]
keys = ("name", "found", "version", "detection method", "openblas configuration")
for k in ("blas", "lapack"):
    print(k, *(nd[k].get(x) for x in keys))
both = (*keys, "include directory", "lib directory")
print("same as scipy", all(nd[k].get(x) == sd[k].get(x) for k in ("blas", "lapack") for x in both))
print("ilp64", lapack_lite._ilp64)
"""

_OPENBLAS_BUILT = (
    "openblas True 0.3.34 pkgconfig USE_64BITINT= DYNAMIC_ARCH=0 DYNAMIC_OLDER= NO_CBLAS="
    " NO_LAPACK= NO_LAPACKE=1 NO_AFFINITY=1 USE_OPENMP=0 WASM128_GENERIC MAX_THREADS=1"
)


def test_numpy_runs_on_the_sets_openblas(artifacts_ready: Path) -> None:
    """numpy's BLAS and LAPACK are OpenBLAS 0.3.34, the one scipy uses, as numpy reports them:
    one thread, no OpenMP, generic WebAssembly kernels, the same entries as scipy's, and 32-bit
    LAPACK integers."""
    want = f"blas {_OPENBLAS_BUILT}\nlapack {_OPENBLAS_BUILT}\nsame as scipy True\nilp64 False\n"
    assert _quiet(OPENBLAS_CONFIG) == want


RANK_DEFICIENT = """
import numpy as np
from scipy.linalg import lapack

rng = np.random.default_rng(99)
num, sci = [], []
for _ in range(300):
    n = int(rng.integers(3, 8))
    k = int(rng.integers(1, n))
    a = (rng.integers(-5, 6, size=(n, k)) @ rng.integers(-5, 6, size=(k, n))).astype(float)
    if rng.random() < 0.5:
        a = a * 0.1
    try:
        r = np.linalg.inv(a)
        num.append("N" if np.isnan(r).all() else "F" if np.isfinite(r).all() else "M")
    except np.linalg.LinAlgError:
        num.append("E")
    info = lapack.dgesv(a, np.eye(n))[-1]
    sci.append("E" if info > 0 else "F" if info == 0 else "?")
print("numpy", "".join(num))
print("scipy", "".join(sci))
print("agree", sum(p == q for p, q in zip(num, sci)))
"""

# The program's answer for each matrix (E: raises, or LAPACK's info > 0; F: finite): the same on
# every host, since WebAssembly's floating point and the program's bytes are.
RANK_DEFICIENT_PROGRAM = (
    "FEEFEFFFFEEFFEEEFEFEEFFFEEEFFEEFEFEEFFFFFFFEFFFFEFFEFEEEFEEFEFFEEEEFEFFFEFF"
    "EFEFEEEFFEFEFFEFFEEEFEFFEFEFEEEFFFFFFFFEFFFEFEEEFFEFFEEFEFEEFFFFEFFFEFFFFEE"
    "FEFEEFEFFFFFEFFFEFFEEEEFFEFFFEEEFFEEEFFEFFEFEEFEEFEEEEFEEEEEEEEFFEEFEEFEFFE"
    "FEEEEEFEEEEEEFEFEFEFFEEFEFEEEEEEFEFEEFEFFFFEEEEFEEEFFFFEEFEFEEEFEFFEEEEFEFF"
)
# Native numpy 2.5.4 on OpenBLAS 0.3.34 (the macOS arm64 wheel), the same program.
RANK_DEFICIENT_NATIVE = (
    "FEFFEFFFFEFFFEEEFFFEEFFFFEFFFFEFEFEEFFFFFFFEFFFFEFFEFFEFFFEFFFFEFEFFEFFFEFF"
    "FFEFEEFFFEFFFFFFFEEFFEFFEFFFEEEFFFFFFFFEFFFEFFEFFFEFFEEFEFEEFFFFEFFFEFFFFFE"
    "FEFFEFFFFFFFFFFFFFFFEFFFFEFFFFEFFFEFEFFEFFFFEEFEEFFEEEFFFEEEEEEFFEEFEFFEFFE"
    "FEFEFEFEEEEEFFEFEFEFFEFFFFEEEEEEFEFEFFEFFFFFEEFFFEFFFFFEEFEFEEEFEFFEEEEFEFF"
)


def test_a_rank_deficient_matrix_is_never_inverted_where_native_refuses(
    artifacts_ready: Path,
) -> None:
    """numpy's `inv` and scipy's `dgesv` agree on 300 exactly rank-deficient matrices, as both run
    the same OpenBLAS, and their answers are the recorded ones. The program is never finite where
    native numpy raises; it raises at some matrices where native returns a meaningless inverse,
    since WebAssembly has no fused multiply-add to round the pivot away from zero."""
    got = _quiet(RANK_DEFICIENT).splitlines()
    assert got == [
        f"numpy {RANK_DEFICIENT_PROGRAM}",
        f"scipy {RANK_DEFICIENT_PROGRAM}",
        "agree 300",
    ]
    finite = [
        i
        for i, (n, g) in enumerate(zip(RANK_DEFICIENT_NATIVE, RANK_DEFICIENT_PROGRAM, strict=True))
        if n == "E" != g
    ]
    assert finite == []


LINALG_ERRORS = """
import warnings

import numpy as np
from numpy.linalg import lapack_lite

warnings.simplefilter("ignore")
a = np.full((3, 3), np.nan)
b = np.full((3, 1), np.nan)


def kind(x):
    if isinstance(x, dict):
        return repr(x)
    x = np.asarray(x)
    return "all-nan" if np.isnan(x).all() else "finite" if np.isfinite(x).all() else "mixed"


def case(name, fn):
    try:
        r = fn()
        rs = r if isinstance(r, tuple) else (r,)
        out = "returns " + ",".join(kind(x) for x in rs)
    except Exception as e:
        out = f"raises {type(e).__name__}: {e}"
    print(f"{name:22s} {out}", flush=True)


case("svd", lambda: np.linalg.svd(a))
case("svd no uv", lambda: np.linalg.svd(a, compute_uv=False))
case("pinv", lambda: np.linalg.pinv(a))
case("matrix_rank", lambda: np.linalg.matrix_rank(a))
case("norm 2", lambda: np.linalg.norm(a, 2))
case("cond", lambda: np.linalg.cond(a))
case("lstsq", lambda: np.linalg.lstsq(a, b, rcond=None)[0])
case("eigh", lambda: np.linalg.eigh(a))
case("eigvalsh", lambda: np.linalg.eigvalsh(a))
case("eig", lambda: np.linalg.eig(a))
case("inv", lambda: np.linalg.inv(a))
case("solve", lambda: np.linalg.solve(a, b))
case("cholesky", lambda: np.linalg.cholesky(a))
case("qr", lambda: np.linalg.qr(a))
case("det", lambda: np.linalg.det(a))
case("xerbla", lambda: lapack_lite.xerbla())
one = np.array([[1.0]])
case("dorgqr lda 0", lambda: lapack_lite.dorgqr(1, 1, 1, one, 0, one, one, 0, 0))
"""

_SVD = "raises LinAlgError: SVD did not converge"
_EIG = "raises LinAlgError: Eigenvalues did not converge"
# Native numpy 2.5.4 on OpenBLAS 0.3.34 (the macOS arm64 wheel), the same program: Python's lines,
# then OpenBLAS's own xerbla line, which C's stdout writes when it flushes.
LINALG_ERRORS_NATIVE = "".join(
    f"{name:22s} {out}\n"
    for name, out in (
        ("svd", _SVD),
        ("svd no uv", _SVD),
        ("pinv", _SVD),
        ("matrix_rank", _SVD),
        ("norm 2", _SVD),
        ("cond", "returns all-nan"),
        ("lstsq", _SVD + " in Linear Least Squares"),
        ("eigh", _EIG),
        ("eigvalsh", _EIG),
        ("eig", "raises LinAlgError: Array must not contain infs or NaNs"),
        ("inv", "returns all-nan"),
        ("solve", "returns all-nan"),
        ("cholesky", "returns mixed"),
        ("qr", "returns all-nan,mixed"),
        ("det", "returns all-nan"),
        ("xerbla", "raises ValueError: On entry to test parameter number -1 had an illegal value"),
        ("dorgqr lda 0", "returns {'dorgqr_': 0, 'info': -5}"),
    )
)
LINALG_XERBLA_NATIVE = [" ** On entry to DORGQR parameter number  5 had an illegal value"]


def test_numpy_linalg_errors_are_native_numpys_on_openblas(artifacts_ready: Path) -> None:
    """A matrix of nan, and LAPACK's argument errors, behave as in native numpy on OpenBLAS: the
    SVD family but `cond`, lstsq and eigh raise LinAlgError; inv, solve, cholesky, qr and det
    return nans; `xerbla()` raises numpy's ValueError; and an illegal argument makes OpenBLAS print
    its own line and return. OpenBLAS's lines come through C's stdout, whose order against
    Python's is not fixed, so they are compared apart."""
    lines = _quiet(LINALG_ERRORS).splitlines(keepends=True)
    xerbla = sorted(t.rstrip("\n") for t in lines if t.startswith(" ** On entry to"))
    rest = "".join(t for t in lines if not t.startswith(" ** On entry to"))
    assert rest == LINALG_ERRORS_NATIVE
    assert xerbla == LINALG_XERBLA_NATIVE
