"""scipy in the `python` program, with nothing writable as a run has by default: an error from C
or Fortran reaches Python as scipy's own exception, what would start a thread or a process runs
serially or fails at once by name, and nothing needs a temporary file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready
from tests_wasiverse._python_program_cases import printed, python_json, run_python

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

# An import of scipy and one small computation, with room; a hang ends here.
FUEL = 60 * 10**9


def _scipy(code: str) -> Any:
    return python_json(code, max_fuel=FUEL)


SINGULAR = """
import json
import numpy as np
from scipy import linalg
try:
    linalg.solve(np.array([[1.0, 2.0], [2.0, 4.0]]), np.array([1.0, 1.0]))
    got = "returned"
except linalg.LinAlgError as e:
    got = type(e).__name__
print(json.dumps({"singular": got}))
"""


def test_a_singular_solve_raises_linalgerror(artifacts_ready: Path) -> None:
    """LAPACK's error code reaches Python as `LinAlgError`."""
    assert _scipy(SINGULAR) == {"singular": "LinAlgError"}


COLLINEAR = """
import json
import numpy as np
from scipy.spatial import ConvexHull, QhullError
try:
    ConvexHull(np.array([[0.0, 0.0], [1.0, 1.0], [2.0, 2.0], [3.0, 3.0]]))
    got = "returned"
except QhullError as e:
    got = [type(e).__name__, "QH6154" in str(e)]
print(json.dumps({"collinear": got}))
"""


def test_a_flat_convex_hull_raises_qhullerror(artifacts_ready: Path) -> None:
    """qhull's `longjmp` and its message stream, kept in memory, reach Python as `QhullError`
    with qhull's own message code."""
    assert _scipy(COLLINEAR) == {"collinear": ["QhullError", True]}


CALLBACK_RAISES = """
import json
from scipy import integrate, optimize
def bad(x):
    raise ValueError("from the callback")
out = {}
for name, call in (("brentq", lambda: optimize.brentq(bad, 0.0, 1.0)),
                   ("quad", lambda: integrate.quad(bad, 0.0, 1.0))):
    try:
        call()
        out[name] = "returned"
    except ValueError as e:
        out[name] = str(e)
print(json.dumps(out))
"""


def test_an_exception_in_a_python_callback_comes_back_through_c(artifacts_ready: Path) -> None:
    """A ValueError raised in a Python function that scipy's root finder and QUADPACK call back
    reaches the caller."""
    want = {"brentq": "from the callback", "quad": "from the callback"}
    assert _scipy(CALLBACK_RAISES) == want


INFEASIBLE = """
import json
from scipy.optimize import linprog
r = linprog([1.0, 1.0], A_ub=[[1.0, 1.0], [-1.0, -1.0]], b_ub=[1.0, -2.0], method="highs")
print(json.dumps({"status": r.status}))
"""


def test_highs_reports_an_infeasible_problem(artifacts_ready: Path) -> None:
    """HiGHS, on one thread, reports an infeasible problem (status 2)."""
    assert _scipy(INFEASIBLE) == {"status": 2}


WORKERS = """
import json
import numpy as np
from scipy import fft, optimize, spatial
out = {}
x = np.arange(64.0) % 7
out["fft"] = bool(np.array_equal(fft.fft(x, workers=4), fft.fft(x, workers=1)))
def raised(call):
    try:
        call()
        return "returned"
    except Exception as e:
        return type(e).__name__
out["differential_evolution"] = raised(
    lambda: optimize.differential_evolution(optimize.rosen, [(-1, 1)] * 2,
                                            workers=2, maxiter=2, seed=1, updating="deferred"))
tree = spatial.cKDTree(np.arange(30.0).reshape(10, 3))
out["cKDTree.query"] = raised(lambda: tree.query(np.zeros((4, 3)), workers=2))
print(json.dumps(out))
"""


def test_workers_run_serially_or_fail_at_once(artifacts_ready: Path) -> None:
    """`scipy.fft`'s `workers` runs serially with the same answer; a process pool
    (`differential_evolution(workers=2)`) fails at once, as WASI has no pipe, and threads
    (`cKDTree.query(workers=2)`) fail at once with RuntimeError, within the fuel limit."""
    want = {
        "fft": True,
        "differential_evolution": "AttributeError",
        "cKDTree.query": "RuntimeError",
    }
    assert _scipy(WORKERS) == want


ODR = """
import json
try:
    import scipy.odr
    got = "imported"
except ImportError as e:
    got = str(e)
print(json.dumps({"odr": got}))
"""


def test_scipy_odr_is_left_out_by_name(artifacts_ready: Path) -> None:
    """`scipy.odr` needs ODRPACK, which is Fortran: importing it raises an ImportError that says
    so, and `python -V` names it among what the program lacks."""
    got = _scipy(ODR)["odr"]
    assert "Fortran" in got and "scipy.odr" in got, got
    assert "scipy.odr" in printed(run_python(["-V"]))


MATRIX_MARKET = """
import io, json
import numpy as np
from scipy import io as sio, sparse
out = {}
for name, m in (("sparse", sparse.coo_array(np.array([[1.0, 0.0], [0.0, 2.5]]))),
                ("dense", np.array([[1.0, 2.0], [3.0, 4.5]]))):
    try:
        buf = io.BytesIO()
        sio.mmwrite(buf, m)
        back = sio.mmread(io.BytesIO(buf.getvalue()))
        back = back.toarray() if hasattr(back, "toarray") else back
        want = m.toarray() if hasattr(m, "toarray") else m
        out[name] = bool(np.array_equal(back, want))
    except Exception as e:
        out[name] = f"RAISES {type(e).__name__}: {e}"
print(json.dumps(out))
"""


def test_matrix_market_round_trips_in_memory(artifacts_ready: Path) -> None:
    """`mmwrite` then `mmread` of a sparse and a dense matrix through a buffer give back the same
    matrix: the reader's default parallelism is one thread, where natively it starts a pool."""
    assert _scipy(MATRIX_MARKET) == {"sparse": True, "dense": True}


SOBOL = """
import json
from scipy.stats import qmc
pts = qmc.Sobol(d=2, scramble=False).random(4)
print(json.dumps({"points": pts.tolist()}))
"""


def test_sobol_needs_nothing_writable(artifacts_ready: Path) -> None:
    """The first four points of the two-dimensional Sobol sequence: its direction numbers are read
    from the archive without a temporary file, so they are not all zero."""
    want = {"points": [[0.0, 0.0], [0.5, 0.5], [0.75, 0.25], [0.25, 0.75]]}
    assert _scipy(SOBOL) == want


CTYPES_VALUES = """
import io, json, math
from scipy import stats
from scipy.io import arff
text = "@relation r\\n@attribute a numeric\\n@attribute b numeric\\n@data\\n1,2\\n3,4\\n"
calls = {
    "geninvgauss": lambda: math.isfinite(stats.geninvgauss.cdf(1.0, 2.0, 1.5)),
    "genhyperbolic": lambda: math.isfinite(stats.genhyperbolic.cdf(0.5, 1.0, 1.5, 0.5)),
    "studentized_range": lambda: math.isfinite(stats.studentized_range.cdf(3.0, 3, 10)),
    "loadarff": lambda: [list(r) for r in arff.loadarff(io.StringIO(text))[0].tolist()],
}
out = {}
for name, call in calls.items():
    try:
        out[name] = call()
    except Exception as e:
        out[name] = f"RAISES {type(e).__name__}: {e}"
print(json.dumps(out))
"""


def test_the_ctypes_values_scipy_makes(artifacts_ready: Path) -> None:
    """Three distributions pass their parameters to C as a `ctypes.c_void_p`, and `loadarff`
    computes `ctypes.c_ulong(-1).value`; each returns a finite number or its records."""
    assert _scipy(CTYPES_VALUES) == {
        "geninvgauss": True,
        "genhyperbolic": True,
        "studentized_range": True,
        "loadarff": [[1.0, 2.0], [3.0, 4.0]],
    }


ADDRESS = """
import ctypes, json
import numpy as np
a = np.arange(5.0)
p = a.ctypes.data_as(ctypes.c_void_p)
address = a.__array_interface__["data"][0]
print(json.dumps({"equal": p.value == address, "data": a.ctypes.data == address,
                  "kept": p._arr is a, "fits": 0 < p.value < 2**32}))
"""


def test_ndarray_ctypes_gives_the_arrays_address(artifacts_ready: Path) -> None:
    """`ndarray.ctypes.data_as(ctypes.c_void_p).value` and `.ctypes.data` are the array's 32-bit
    address, and the pointer keeps the array alive."""
    assert _scipy(ADDRESS) == {"equal": True, "data": True, "kept": True, "fits": True}


SOBOL_OPTIONS = """
import json
from scipy import optimize
def sphere(x):
    return float((x**2).sum())
out = {}
for name, call in (
    ("differential_evolution", lambda: optimize.differential_evolution(
        sphere, [(-1, 1)] * 2, init="sobol", rng=1, maxiter=1000, popsize=16)),
    ("shgo", lambda: optimize.shgo(sphere, [(-1, 1)] * 2, sampling_method="sobol", n=32)),
):
    try:
        r = call()
        out[name] = [bool(r.success), bool(float(r.fun) < 1e-8)]
    except Exception as e:
        out[name] = f"RAISES {type(e).__name__}: {e}"
print(json.dumps(out))
"""


def test_the_sobol_options_find_the_minimum(artifacts_ready: Path) -> None:
    """`differential_evolution(init="sobol")` and `shgo(sampling_method="sobol")` find the minimum
    of a two-dimensional sphere with nothing writable."""
    want = {"differential_evolution": [True, True], "shgo": [True, True]}
    assert _scipy(SOBOL_OPTIONS) == want
