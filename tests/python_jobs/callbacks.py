"""Golden job: C callbacks that CPython calls through a pointer of a fixed type. Each one
here was defined with fewer parameters than CPython passes, which native code tolerates and
WebAssembly traps on (`indirect call type mismatch`): numpy's, the last three of them private
and found by the callback scan, then kiwisolver's 17 no-argument methods and 4 strength getters
and Pillow's two Arrow export methods. `Solver.dump()` prints from C, so Python's output is
flushed before it and it goes last.
Usage: callbacks.py <data dir> <out dir> (both unused)."""

import copy
import pickle
import sys
import warnings

import kiwisolver as k
import numpy as np
import pandas
from PIL import Image


def step(label, run):
    try:
        print(label, *run())
    except Exception as e:
        print(label, type(e).__name__, e)


print(
    f"versions python={sys.version_info[0]}.{sys.version_info[1]} numpy={np.__version__}"
    f" pandas={pandas.__version__}"
)
for value in (
    np.float64(1.5),
    np.int32(3),
    np.bool_(True),
    np.str_("a"),
    np.datetime64("2017-08-25"),
    np.void(b"a"),
):
    step("copy", lambda v=value: (repr(copy.copy(v)), type(copy.copy(v)).__name__))


def dtype_set():
    a = np.zeros(4, np.int32)
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        a.dtype = np.float32
    return a, [x.category.__name__ for x in w]


step("dtype", dtype_set)
m = np._core._multiarray_umath


def sfloat():
    SF = m._get_sfloat_dtype()
    np._ScaledFloatTestDType = SF  # pickle finds the type by its repr, as numpy's own test does
    d = pickle.loads(pickle.dumps(SF(2.0)))
    return type(d).__name__, d.get_scaling()


def castingimpl():
    c = m._get_castingimpl(np.dtypes.Float64DType, np.dtypes.Int64DType)
    return type(c).__name__, c._supports_unaligned


step("sfloat", sfloat)
step("castingimpl", castingimpl)
step("scalar_input", lambda: (m._array_converter(1, [2]).scalar_input,))

print(f"versions python={sys.version_info[0]}.{sys.version_info[1]} kiwisolver={k.__version__}")
x = k.Variable("x")
x.setContext("ctx")
s = k.Solver()
c = x + 2 >= 10
s.addConstraint(c)
s.updateVariables()
e = c.expression()
t = e.terms()[0]
print(x.name(), x.context(), x.value())
print(c.op(), c.strength(), c.violated(), e.constant(), e.value(), len(e.terms()))
print(t.variable().name(), t.coefficient(), t.value())
print(k.strength.weak, k.strength.medium, k.strength.strong, k.strength.required)
print(len(s.dumps()) > 0)
s.reset()
print(x.value())
im = Image.new("RGBA", (2, 2), (1, 2, 3, 4))
print(type(im.im.__arrow_c_schema__()).__name__, type(im.im.__arrow_c_array__()).__name__)

sys.stdout.flush()
s.dump()
