"""Where a package of the `python` program needs what the sandbox or the set does not have (a
thread, a process, the network, a compiled package the set does not carry, a writable home), it
fails at once with an exception that names what is missing, and what it can do without works.
"""

from __future__ import annotations

import json
from pathlib import Path

import wasiverse

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready
from tests_wasiverse._python_program_cases import MPL_ENV, STDLIB_ZIP, printed, python, python_json

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

# An import of scikit-learn or statsmodels and a small fit, with room; a hang ends here.
HEAVY = {"max_fuel": 80 * 10**9}


FOLIUM_LACKS = """
import json, sys
import folium
out = {"requests": "requests" in sys.modules}
try:
    folium.GeoJson("https://example.invalid/a.json")
    out["url"] = None
except ModuleNotFoundError as e:
    out["url"] = [type(e).__name__, e.name]
print(json.dumps(out))
"""


def test_folium_names_requests_only_when_it_fetches(artifacts_ready: Path) -> None:
    """folium imports without requests, which the set lacks; a `GeoJson` given a URL raises
    ModuleNotFoundError naming it."""
    want = {"requests": False, "url": ["ModuleNotFoundError", "requests"]}
    assert python_json(FOLIUM_LACKS) == want


ALTAIR_LACKS = """
import io, json, sys
import altair as alt
import pandas as pd
chart = alt.Chart(pd.DataFrame({"a": [1, 2], "b": [3, 4]})).mark_bar().encode(x="a", y="b")
out = {}
for label, call in (
    ("png", lambda: chart.save(io.BytesIO(), format="png")),
    ("inline", lambda: chart.to_html(inline=True)),
):
    try:
        call()
        out[label] = None
    except Exception as e:
        out[label] = [type(e).__name__, "vl-convert-python" in str(e)]
out["cdn"] = "https://cdn.jsdelivr.net/npm/vega-lite@" in chart.to_html()
out["loaded"] = sorted(n for n in ("vl_convert", "anywidget", "vegafusion") if n in sys.modules)
print(json.dumps(out))
"""


def test_altair_names_vl_convert_for_images_and_inline_pages(artifacts_ready: Path) -> None:
    """altair writes images, and HTML with Vega inside, only through vl-convert-python, which the
    set lacks: a PNG save raises ValueError naming it and an inline page ImportError. Its plain
    page loads Vega-Lite from the CDN in the browser, and importing altair loads none of its
    optional packages."""
    assert python_json(ALTAIR_LACKS) == {
        "png": ["ValueError", True],
        "inline": ["ImportError", True],
        "cdn": True,
        "loaded": [],
    }


FPDF_LACKS = """
import io, json
import pypdf
from fpdf import FPDF
from fpdf.enums import EncryptionMethod
out = {}
try:
    FPDF().set_text_shaping(True)
    out["shaping"] = None
except Exception as e:
    out["shaping"] = [type(e).__name__, "uharfbuzz" in str(e)]
try:
    FPDF().set_encryption(owner_password="owner", encryption_method=EncryptionMethod.AES_128)
    out["aes"] = None
except Exception as e:
    out["aes"] = [type(e).__name__, "cryptography" in str(e)]
pdf = FPDF()
pdf.set_encryption(owner_password="owner", user_password="user")
pdf.add_page()
pdf.set_font("helvetica", size=12)
pdf.cell(text="sealed with RC4")
reader = pypdf.PdfReader(io.BytesIO(bytes(pdf.output())))
out["rc4"] = [reader.is_encrypted, reader.decrypt("user").name, reader.pages[0].extract_text()]
print(json.dumps(out))
"""


def test_fpdf2_names_uharfbuzz_and_cryptography_and_encrypts_with_rc4(
    artifacts_ready: Path,
) -> None:
    """fpdf2 shapes text only through uharfbuzz and encrypts with AES only through cryptography,
    neither of which the set carries: each raises naming the package. RC4 is fpdf2's own code, so
    a document encrypted with it is written, and pypdf opens it with the user password."""
    assert python_json(FPDF_LACKS) == {
        "shaping": ["FPDFException", True],
        "aes": ["OSError", True],
        "rc4": [True, "USER_PASSWORD", "sealed with RC4"],
    }


RICH_THREADS = """
import io, json
from rich.console import Console
from rich.progress import Progress, track
out = {}
try:
    for _ in track(range(3)):
        pass
    out["track"] = None
except RuntimeError as e:
    out["track"] = [type(e).__name__, "thread" in str(e)]
console = Console(file=io.StringIO(), width=60)
with Progress(console=console, auto_refresh=False) as progress:
    task = progress.add_task("work", total=3)
    for _ in range(3):
        progress.advance(task)
out["finished"] = progress.finished
out["rendered"] = "work" in console.file.getvalue()
print(json.dumps(out))
"""


def test_rich_progress_needs_no_thread_when_it_does_not_refresh_itself(
    artifacts_ready: Path,
) -> None:
    """rich's live displays refresh from a thread, which a program cannot start, so `track` raises
    RuntimeError naming the thread; a `Progress` that does not refresh itself runs to the end and
    renders."""
    assert python_json(RICH_THREADS) == {
        "track": ["RuntimeError", True],
        "finished": True,
        "rendered": True,
    }


BARCODE_LACKS = """
import importlib.resources, importlib.util, io, json
import barcode
from barcode.writer import ImageWriter
from PIL import Image
out = {"docs": importlib.util.find_spec("docs") is not None}
out["fonts"] = importlib.resources.files("barcode").joinpath("fonts").is_dir()
code = barcode.get("ean13", "5901234123457", writer=ImageWriter())
try:
    code.write(io.BytesIO())
    out["text"] = None
except ImportError as e:
    out["text"] = [type(e).__name__, "_imagingft" in str(e)]
png = io.BytesIO()
code.write(png, options={"write_text": False})
png.seek(0)
image = Image.open(png)
out["png"] = [image.format, image.mode, image.width > 0]
print(json.dumps(out))
"""


def test_a_barcode_png_needs_freetype_only_for_its_text(artifacts_ready: Path) -> None:
    """python-barcode draws its text through Pillow's FreeType module, which the set lacks, so a
    PNG with text raises ImportError naming it; without the text it writes a PNG Pillow reads
    back. The archive holds neither the wheel's stray `docs` package nor its font."""
    assert python_json(BARCODE_LACKS) == {
        "docs": False,
        "fonts": False,
        "text": ["ImportError", True],
        "png": ["PNG", "RGB", True],
    }


DRAWSVG_LACKS = """
import json, sys
import drawsvg as draw
out = {"files": sorted({m.__file__ for n, m in sys.modules.items() if n.startswith("drawsvg")})}
d = draw.Drawing(20, 20)
d.append(draw.Circle(10, 10, 5))
out["rasterize"] = d.rasterize().png_data[:8].hex()
try:
    import drawsvg.color
except ImportError as e:
    cause = e.__cause__
    out["color"] = [type(e).__name__, type(cause).__name__, getattr(cause, "name", None)]
try:
    d.embed_google_font("Permanent Marker", text="x")
except Exception as e:
    out["google font"] = [type(e).__name__, str(getattr(e, "reason", e))]
try:
    import drawsvg.widgets
except ImportError as e:
    out["widgets"] = [type(e).__name__, e.name]
print(json.dumps(out))
"""


def test_drawsvg_rasterizes_and_names_what_it_lacks(artifacts_ready: Path) -> None:
    """drawsvg imports from the archive, draws, and rasterizes to PNG through CairoSVG; its colour
    helpers need pwkit, a Google font needs the network (there is no HTTPS handler and no network),
    and its widgets need ipywidgets: each raises naming what is missing."""
    got = python_json(DRAWSVG_LACKS)
    files = got.pop("files")
    assert files and all(f.startswith(STDLIB_ZIP + "/") for f in files), files
    assert got == {
        "rasterize": "89504e470d0a1a0a",
        "color": ["ImportError", "ModuleNotFoundError", "pwkit"],
        "google font": ["URLError", "unknown url type: https"],
        "widgets": ["ModuleNotFoundError", "ipywidgets"],
    }


HOME = "import os\nprint(os.environ['HOME'])\n"

LOAD_DATASET = (
    HOME
    + """
import seaborn
try:
    seaborn.load_dataset("tips")
    print("loaded")
except Exception as e:
    print(type(e).__name__, repr(getattr(e, "filename", None)))
"""
)


def test_seaborn_cannot_cache_a_dataset_in_a_read_only_home(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """With only a writable folder for Matplotlib, `load_dataset` raises PermissionError naming
    its cache folder under the program's home, which is not writable, before it fetches
    anything; nothing is left in the caller's folder but Matplotlib's cache."""
    done = python(
        LOAD_DATASET,
        grants=[wasiverse.Grant(str(tmp_path), "/cfg", writable=True)],
        env={"MPLCONFIGDIR": "/cfg"},
    )
    home, said = printed(done).splitlines()
    assert said == f"PermissionError '{home}/.cache'", said
    assert not (tmp_path / "~").exists(), sorted(p.name for p in tmp_path.iterdir())


SKLEARN_LACKS = (
    HOME
    + """
import json
from sklearn.datasets import fetch_california_housing, load_sample_images
out = {}
try:
    load_sample_images()
except Exception as e:
    out["images"] = [type(e).__name__, getattr(e, "name", None)]
try:
    fetch_california_housing()
except Exception as e:
    out["fetch"] = [type(e).__name__, getattr(e, "filename", None)]
print(json.dumps(out))
"""
)


def test_scikit_learn_says_what_it_lacks(artifacts_ready: Path) -> None:
    """With a run's defaults: the sample photographs are left out of the set, so
    `load_sample_images()` raises ModuleNotFoundError naming their package; a fetcher's cache
    folder is under the program's home, which is not writable, so `fetch_california_housing()`
    raises PermissionError on that folder before any download."""
    home, said = printed(python(SKLEARN_LACKS, **HEAVY)).splitlines()
    assert json.loads(said) == {
        "images": ["ModuleNotFoundError", "sklearn.datasets.images"],
        "fetch": ["PermissionError", f"{home}/scikit_learn_data"],
    }


SM_LACKS = """
import json
import statsmodels.api as sm
from statsmodels.tsa.x13 import x13_arima_analysis
out = {}
try:
    x13_arima_analysis(sm.datasets.co2.load_pandas().data["co2"].resample("MS").mean().ffill())
except Exception as e:
    out["x13"] = type(e).__name__
try:
    sm.datasets.get_rdataset("iris")
except Exception as e:
    out["rdataset"] = [type(e).__name__, str(getattr(e, "reason", e))]
print(json.dumps(out))
"""


def test_statsmodels_says_what_it_lacks(artifacts_ready: Path) -> None:
    """X-13ARIMA-SEATS is a program statsmodels starts in a process, which the program neither
    carries nor can start, so `x13_arima_analysis` raises X13NotFoundError; `get_rdataset`
    downloads, and there is no HTTPS handler."""
    assert python_json(SM_LACKS, **HEAVY) == {
        "x13": "X13NotFoundError",
        "rdataset": ["URLError", "unknown url type: https"],
    }


SM_HDR = """
import json
import matplotlib
matplotlib.use("Agg")
import statsmodels.api as sm
data = sm.datasets.elnino.load_pandas().data
try:
    sm.graphics.hdrboxplot(data.iloc[:, 1:].to_numpy(), rng=0, kernel_rng=0)
    out = None
except Exception as e:
    out = [type(e).__name__, str(e)]
print(json.dumps({"hdrboxplot": out}))
"""


def test_hdrboxplot_needs_a_process_pool(artifacts_ready: Path) -> None:
    """`hdrboxplot` maps its search over a process pool, which needs `os.pipe`, so it raises where
    natively it draws."""
    got = python_json(SM_HDR, root=True, env=MPL_ENV, **HEAVY)
    assert got == {"hdrboxplot": ["AttributeError", "module 'os' has no attribute 'pipe'"]}
