"""Drawing in the `python` program: cairocffi draws through the cairo built into the program, its
text in Matplotlib's DejaVu fonts, and fails by name where the sandbox cannot follow; Matplotlib
finds its own data, its C++ errors reach Python as native's, and its solvers and contours run on
one thread; Pillow goes on after a broken JPEG and after a division that overflows.
"""

from __future__ import annotations

import re
from pathlib import Path

import wasiverse

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._python_program_cases import (
    MPL_ENV,
    describe,
    expected,
    job_script,
    printed,
    python,
)

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

# Each family drawn through `select_font_face`, against a face made directly from the DejaVu file
# the font map should choose, and against cairo's own face of the same family (`@cairo:`), the
# stroke font cairo draws without fontconfig.
TEXT = """
import hashlib, importlib.util, os
import cairocffi as cairo
import _cairocffi_api
api = _cairocffi_api
ttf = os.path.join(list(importlib.util.find_spec("matplotlib").submodule_search_locations)[0],
                   "mpl-data", "fonts", "ttf")
keep = []

def explicit(name):
    data = open(os.path.join(ttf, name), "rb").read()
    buf = api.ffi.new("unsigned char[]", data)
    keep.append(buf)
    face = cairo.FontFace._from_pointer(
        api.lib.wasi_cairo_ft_face_from_memory(buf, len(data), 0), incref=False)
    return lambda c: c.set_font_face(face)

def draw(set_font):
    s = cairo.ImageSurface(cairo.FORMAT_ARGB32, 120, 60)
    c = cairo.Context(s)
    c.set_source_rgb(1, 1, 1)
    c.paint()
    c.set_source_rgb(0, 0, 0)
    set_font(c)
    c.set_font_size(40)
    c.move_to(4, 46)
    c.show_text("Hg")
    s.flush()
    return hashlib.sha256(bytes(s.get_data())).hexdigest()

N, I, B = cairo.FONT_SLANT_NORMAL, cairo.FONT_SLANT_ITALIC, cairo.FONT_WEIGHT_BOLD
W = cairo.FONT_WEIGHT_NORMAL
for family, slant, weight, file in [
    ("sans-serif", N, W, "DejaVuSans.ttf"),
    ("serif", N, B, "DejaVuSerif-Bold.ttf"),
    ("monospace", I, W, "DejaVuSansMono-Oblique.ttf"),
]:
    mapped = draw(lambda c: c.select_font_face(family, slant, weight))
    own = draw(lambda c: c.select_font_face("@cairo:" + family, slant, weight))
    print(family, mapped == draw(explicit(file)), mapped != own)
"""


def test_cairo_draws_text_in_dejavu(artifacts_ready: Path) -> None:
    """ "Hg" drawn through `select_font_face` with a generic family is, pixel for pixel, the text
    drawn with the DejaVu face made from the file the map names, and differs from cairo's own
    stroke font of that family, so both sides cannot be the stroke font."""
    assert printed(python(TEXT)) == "sans-serif True True\nserif True True\nmonospace True True\n"


LIMITS = """
import array, gc, io
import cairocffi as cairo

try:
    cairo.PSSurface(io.BytesIO(), 10, 10)
except OSError as e:
    print("ps", type(e).__name__, "temporary file" in str(e))

def fill(make):
    live = [make() for _ in range(128)]
    try:
        make()
    except MemoryError as e:
        print("pool full:", e)
    del live
    gc.collect()
    print("again", type(make()).__name__)

fill(lambda: cairo.SVGSurface(io.BytesIO(), 10, 10))
fill(lambda: cairo.ImageSurface(cairo.FORMAT_ARGB32, 2, 2, data=array.array("B", bytes(16))))
"""
FULL = "pool full: 128 {} callbacks are alive, the most this build of cairocffi has\n"
LIMITS_OUT = (
    "ps OSError True\n"
    + FULL.format("cairo_write_func_t")
    + "again SVGSurface\n"
    + FULL.format("cairo_destroy_func_t")
    + "again ImageSurface\n"
)


def test_cairo_names_the_limits_it_meets(artifacts_ready: Path) -> None:
    """A PostScript surface raises cairo's temporary-file error; the 129th live stream surface
    and the 129th image surface over a buffer each raise MemoryError naming the pool, and a new
    one works once the others are dropped. cairo is the version the set was built with."""
    assert printed(python(LIMITS)) == LIMITS_OUT
    version = "import cairocffi; print(cairocffi.cairo_version_string())"
    assert printed(python(version)) == "1.18.6\n"


# A call through a C function pointer, which only cffi's ABI mode makes: the program has no way
# to make it, and stops.
POINTER_CALL = """
import _cairocffi_api as api
f = api.ffi.cast("void(*)(void *)", api.ffi.addressof(api.lib, "_wasi_cairo_destroy_0"))
print("calling", flush=True)
f(api.ffi.NULL)
print("returned")
"""


def test_a_call_through_a_c_function_pointer_stops_the_run(artifacts_ready: Path) -> None:
    """The run is stopped at the call, after what it printed before it, and the next run works."""
    done = python(POINTER_CALL)
    assert done.exit_code is None and done.stopped is not None, describe(done)
    assert done.stdout == b"calling\n", describe(done)
    assert printed(python("import cairocffi; print('again')")) == "again\n"


REPLACE = """
import sys
sys.path.append("/mine")
sys.path.remove("/mine")
sys.path.insert(0, "/mine")
import cairosvg
print(cairosvg.WHICH, cairosvg.__file__)
"""


def test_a_program_may_import_its_own_cairosvg(artifacts_ready: Path, tmp_path: Path) -> None:
    """A CairoSVG in a folder the program puts ahead of the archive on its path is the one
    imported."""
    (tmp_path / "cairosvg").mkdir()
    (tmp_path / "cairosvg" / "__init__.py").write_text("WHICH = 'mine'\n")
    done = python(REPLACE, grants=[wasiverse.Grant(str(tmp_path), "/mine")])
    assert printed(done) == "mine /mine/cairosvg/__init__.py\n"


DPI = """
import matplotlib
matplotlib.use("agg")
import matplotlib.pyplot as plt
fig, ax = plt.subplots()
ax.plot([1, 2, 3])
try:
    fig.savefig("/out/bad.png", dpi=-1)
except Exception as e:
    print(type(e).__name__, e)
import os
print(os.listdir("/out"))
"""


def test_savefig_refuses_a_negative_dpi(artifacts_ready: Path, tmp_path: Path) -> None:
    """A C++ exception inside Matplotlib's Agg backend reaches Python as native's ValueError, and
    no file is left behind."""
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / ".keep").write_bytes(b"")
    done = python(DPI, root=tmp_path, env=MPL_ENV)
    assert printed(done) == "ValueError dpi must be positive\n['.keep']\n"


KIWI = """
import kiwisolver
x = kiwisolver.Variable("x")
s = kiwisolver.Solver()
s.addConstraint(x >= 10)
try:
    s.addConstraint(x <= 5)
except kiwisolver.UnsatisfiableConstraint as e:
    print("UnsatisfiableConstraint", type(e).__module__)
print(kiwisolver.__version__, x.value())
"""


def test_kiwisolver_raises_unsatisfiable_constraint(artifacts_ready: Path) -> None:
    """Contradictory required constraints raise kiwisolver's own exception, thrown in C++ and
    caught in Python, and the solver still holds the first constraint."""
    assert printed(python(KIWI)) == "UnsatisfiableConstraint kiwisolver.exceptions\n1.5.1 0.0\n"


THREADS = """
import numpy as np, contourpy
x = np.linspace(-2.0, 2.0, 201)
X, Y = np.meshgrid(x, x)
Z = np.sin(3.0 * X) * np.cos(2.0 * Y) + 0.1 * X
serial = contourpy.contour_generator(X, Y, Z, name="serial", line_type="Separate", chunk_count=16)
threaded = contourpy.contour_generator(
    X, Y, Z, name="threaded", line_type="Separate", chunk_count=16, thread_count=4
)
a, b = serial.lines(0.3), threaded.lines(0.3)
same = len(a) == len(b) and all(np.array_equal(p, q) for p, q in zip(a, b))
print(contourpy.max_threads(), threaded.thread_count, len(a), sum(map(len, a)), same)
"""


def test_contourpy_runs_one_thread(artifacts_ready: Path) -> None:
    """`contourpy.max_threads()` is 1, and the `threaded` algorithm asked for four threads runs
    one, with the same lines as `serial` at the same chunk count."""
    fields = printed(python(THREADS)).split()
    assert len(fields) == 5, fields
    max_threads, used, _lines, _points, same = fields
    assert (max_threads, used, same) == ("1", "1", "True"), fields


TRIANGULATION = """
import matplotlib.tri as mtri
try:
    t = mtri.Triangulation([0.0, 1.0, 0.0, 1.0], [0.0, 0.0, 1.0, 1.0])
    print(t.triangles.shape)
except Exception as e:
    print(f"Triangulation(x, y) raises {type(e).__name__}: {e}")
"""


def test_a_delaunay_triangulation_runs(artifacts_ready: Path) -> None:
    """Four points give two triangles, through Matplotlib's qhull, which opens no /dev/null."""
    assert printed(python(TRIANGULATION, root=True, env=MPL_ENV)) == "(2, 3)\n"


CONTOUR = """
import numpy as np
from matplotlib.figure import Figure
fig = Figure()
ax = fig.add_subplot()
z = np.add.outer(np.arange(5.0), np.arange(5.0))
try:
    print(type(ax.contour(z, levels=[2.0, 4.0])).__name__)
except Exception as e:
    print(f"contour raises {type(e).__name__}: {e}")
"""


def test_contour_draws_through_contourpy(artifacts_ready: Path) -> None:
    assert printed(python(CONTOUR, root=True, env=MPL_ENV)) == "QuadContourSet\n"


# One garbage cycle through all four kiwisolver types: the collector clears each type in turn.
KIWI_CYCLE = """
import gc
import kiwisolver as kiwi
gc.disable()
v = kiwi.Variable("x")
t = v * 2.0
e = t + 1.0
c = e >= 0.0
hold = [v, t, e, c]
hold.append(hold)
v.setContext(hold)
print(type(t).__name__, type(e).__name__, type(c).__name__, flush=True)
del v, t, e, c, hold
print("collected", gc.collect() >= 5)
print("ok")
"""


def test_a_cycle_through_kiwisolver_objects_is_collected(artifacts_ready: Path) -> None:
    """A garbage cycle holding a Variable, a Term, an Expression and a Constraint is collected, as
    natively, without the run being stopped."""
    assert printed(python(KIWI_CYCLE)) == "Term Expression Constraint\ncollected True\nok\n"


DATA = """
import os, matplotlib
data = matplotlib.get_data_path()
print(data)
print(len([f for f in os.listdir(os.path.join(data, "fonts", "ttf")) if f.endswith(".ttf")]))
print(matplotlib.rcParams["backend"], matplotlib.matplotlib_fname())
"""


def test_matplotlib_finds_its_data(artifacts_ready: Path) -> None:
    """Matplotlib finds its data beside its package: its 40 bundled fonts and the
    `matplotlibrc` that sets the Agg backend."""
    data = "/usr/local/lib/python315.zip/matplotlib/mpl-data"
    assert printed(python(DATA, root=True)) == f"{data}\n40\nAgg {data}/matplotlibrc\n"


# The byte of the first Huffman table that counts its one-bit codes: the segment's marker (2
# bytes), its length (2) and its class and table id (1) come before it. 255 one-bit codes are
# more than a table may hold, so libjpeg's error handler runs and Pillow's jumps out of the codec.
DHT_ONE_BIT_COUNT = 5
BROKEN_JPEG = f"""
import importlib.util, io
spec = importlib.util.spec_from_file_location("jpeg_images", "/jobs/jpeg_images.py")
job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(job)
from PIL import Image, features
good = job.encode(job.image())
bad = bytearray(good)
bad[good.index(b"\\xff\\xc4") + {DHT_ONE_BIT_COUNT}] = 0xFF
errors = {{}}
for _ in range(300):
    try:
        with Image.open(io.BytesIO(bytes(bad))) as im:
            im.load()
        errors["none"] = errors.get("none", 0) + 1
    except OSError as e:
        errors[str(e)] = errors.get(str(e), 0) + 1
print("broken", errors)
print("default decodes to", job.decoded(good))
print("jpg", features.check("jpg"))
import matplotlib
matplotlib.use("agg")
import matplotlib.pyplot as plt
fig, ax = plt.subplots(figsize=(4, 3), dpi=50)
ax.plot([1, 3, 2])
buf = io.BytesIO()
fig.savefig(buf, format="jpg")
with Image.open(io.BytesIO(buf.getvalue())) as im:
    im.load()
    print("savefig", im.format, im.mode, im.size)
"""


def test_a_broken_jpeg_raises_and_the_next_decodes(artifacts_ready: Path, tmp_path: Path) -> None:
    """A JPEG whose first Huffman table counts 255 one-bit codes raises Pillow's OSError 300 times
    in a row, libjpeg's error handler jumping out of the codec each time; the next good decode in
    the same run gives the pixels native Pillow gives; JPEG support is on; and Matplotlib's
    `savefig(format="jpg")` writes a file that opens as a JPEG."""
    (tmp_path / "jobs").mkdir()
    (tmp_path / "jobs" / "jpeg_images.py").write_bytes(job_script("jpeg_images").read_bytes())
    golden = re.search(rb"^default decodes to .*$", expected("jpeg_images"), re.M)
    assert golden, "jpeg_images.expected has no 'default decodes to' line"
    done = python(BROKEN_JPEG, root=tmp_path, env=MPL_ENV)
    assert printed(done) == (
        "broken {'broken data stream when reading image file': 300}\n"
        f"{golden[0].decode()}\n"
        "jpg True\n"
        "savefig JPEG RGB (200, 150)\n"
    )


# The lowest 32-bit integer over -1 does not fit in 32 bits, and WebAssembly traps on the
# instruction that divides them, which ends the run. The second pixel is ordinary arithmetic.
IMAGE_MATH = """
from PIL import Image, ImageMath
low = Image.new("I", (2, 1), -(2**31))
low.putpixel((1, 0), 7)
divisor = Image.new("I", (2, 1), -1)
divisor.putpixel((1, 0), 2)
for name, compute in {
    "divide": lambda args: args["a"] / args["b"],
    "modulo": lambda args: args["a"] % args["b"],
    "divide by a number": lambda args: args["a"] / -1,
    "modulo a number": lambda args: args["a"] % -1,
}.items():
    out = ImageMath.lambda_eval(compute, a=low, b=divisor)
    print(name, out.mode, out.getpixel((0, 0)), out.getpixel((1, 0)))
"""


def test_an_image_division_that_overflows_does_not_end_the_run(artifacts_ready: Path) -> None:
    """ImageMath divides the lowest 32-bit integer by -1, and takes its remainder, in a run that
    goes on. The quotient stays the lowest integer, and the remainder is 0."""
    assert printed(python(IMAGE_MATH)) == (
        "divide I -2147483648 3\n"
        "modulo I 0 1\n"
        "divide by a number I -2147483648 -7\n"
        "modulo a number I 0 0\n"
    )


CHART = """
import matplotlib, matplotlib.pyplot as plt, os
plt.bar(["east", "west"], [165, 80])
plt.show()
print(matplotlib.rcParams["font.size"], os.path.exists(matplotlib.get_cachedir()))
"""


def test_matplotlib_draws_in_a_run_with_no_folder_to_write(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A default run grants no folder. Matplotlib starts there all the same, says nothing, and
    draws. Settings in a folder that only reads are used, and a folder that can be written keeps
    the list of fonts for the next start."""

    def drawn(**options: object) -> list[str]:
        done = wasiverse.run("python", ["-c", CHART], results=True, figures=True, **options)
        assert (done.exit_code, done.stderr) == (0, b""), done.stderr.decode(errors="replace")
        images = [d.data["image/png"] for d in done.displays]
        assert len(images) == 1 and images[0].startswith(b"\x89PNG"), done.displays
        return done.stdout.decode().split()

    assert drawn() == ["10.0", "False"]
    settings = tmp_path / "settings"
    settings.mkdir()
    (settings / "matplotlibrc").write_text("font.size: 14.0\n", encoding="utf-8")
    read = wasiverse.Grant(str(settings), "/mpl")
    assert drawn(grants=[read], env={"MPLCONFIGDIR": "/mpl"}) == ["14.0", "True"]
    assert [p.name for p in settings.iterdir()] == ["matplotlibrc"]
    written = wasiverse.Grant(str(settings), "/mpl", writable=True)
    assert drawn(grants=[written], env={"MPLCONFIGDIR": "/mpl"}) == ["14.0", "True"]
    assert any(p.name.startswith("fontlist-") for p in settings.iterdir())


FONT_READS = """
import io
read, was = {}, io.open

class Counted:
    def __init__(self, *args):
        self.file = was(*args)
        self.name = self.file.name
    def read(self, size):
        data = self.file.read(size)
        reads = read.setdefault(self.name.rsplit("/", 1)[1], [])
        reads.append(len(data) == self.file.seek(0, 2) or size)
        return data
    def seek(self, at):
        self.file.seek(at)
    def close(self):
        self.file.close()

import matplotlib.pyplot as plt
io.open = Counted
fig, ax = plt.subplots()
ax.set_title("A title")
fig.savefig(io.BytesIO(), format="png")
print(read["DejaVuSans.ttf"], read["LastResortHE-Regular.ttf"])
"""


def test_matplotlib_reads_a_font_file_once(artifacts_ready: Path) -> None:
    """A font of the usual size is read whole, once, and not in the thousands of small pieces a
    drawing asks for."""
    assert printed(python(FONT_READS, env=MPL_ENV)) == "[True] [True]\n"


DAMAGED_FONT = """
import io
from matplotlib import font_manager, ft2font
whole = font_manager.findfont("DejaVu Sans")
data = bytearray(open(whole, "rb").read())
entry = data.index(b"glyf")
data[entry + 12:entry + 16] = (2 * len(data)).to_bytes(4, "big")
open("/damaged.ttf", "wb").write(data)
def size(source):
    font = ft2font.FT2Font(source)
    font.set_text("The quick brown fox")
    return font.get_width_height()
sizes = [size(source) for source in (whole, "/damaged.ttf", io.BytesIO(data))]
print(sizes[0] == sizes[1] == sizes[2], sizes)
"""


def test_a_font_with_a_table_too_long_for_its_file_draws_its_text(artifacts_ready: Path) -> None:
    """Matplotlib draws such a font, since its glyphs are there, and so does the font's one read."""
    got = printed(python(DAMAGED_FONT, root=True, env=MPL_ENV))
    assert got.startswith("True "), got
