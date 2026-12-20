"""Packages in the `python` program read their own files from its standard library archive, where
natively they are files on disk: templates, datasets, translations, tables and style sheets come
back as the bytes the archive holds, with nothing writable, and each package that has a compiled
part runs its pure-Python path where the set carries none.
"""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

import wasiverse

from tests_wasiverse._fixtures import TEST_ARTIFACTS_DIR, _wasiverse_test_env, artifacts_ready
from tests_wasiverse._python_program_cases import (
    MPL_ENV,
    STDLIB_ZIP,
    printed,
    python,
    python_json,
)

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

# An import of scikit-learn or statsmodels and a small fit or a few loads, with room.
HEAVY = {"max_fuel": 80 * 10**9}


def _archive_names() -> list[str]:
    with zipfile.ZipFile(TEST_ARTIFACTS_DIR / "python-stdlib.zip") as z:
        return z.namelist()


PURE = """
import json, sys, zipfile
import yaml
out = {"libyaml": yaml.__with_libyaml__,
       "C names": sorted(n for n in ("CLoader", "CSafeLoader", "CDumper") if hasattr(yaml, n))}
try:
    import _yaml
    out["_yaml"] = "imported"
except ModuleNotFoundError:
    out["_yaml"] = "ModuleNotFoundError"
import markupsafe
out["markupsafe"] = markupsafe._escape_inner.__module__
import charset_normalizer, charset_normalizer.md
out["md"] = charset_normalizer.md.__file__.endswith(".pyc")
best = charset_normalizer.from_bytes("Grüße aus Köln, Straße und Öl.".encode("utf_16")).best()
out["guess"] = best.encoding
out["mypyc modules"] = sorted(m for m in sys.modules if "__mypyc" in m)
with zipfile.ZipFile("/usr/local/lib/python315.zip") as z:
    out["mypyc members"] = sorted(n for n in z.namelist() if "__mypyc" in n)
print(json.dumps(out))
"""


def test_packages_with_optional_c_parts_run_their_pure_python_paths(artifacts_ready: Path) -> None:
    """pyyaml has no libyaml (no C loaders, no `_yaml`); markupsafe escapes through its Python
    module; charset-normalizer's modules are bytecode and guess an encoding, and no mypyc module
    is in the archive or loaded."""
    assert python_json(PURE) == {
        "libyaml": False,
        "C names": [],
        "_yaml": "ModuleNotFoundError",
        "markupsafe": "markupsafe._native",
        "md": True,
        "guess": "utf_16",
        "mypyc modules": [],
        "mypyc members": [],
    }


THREADPOOLS = """
import json, warnings
warnings.simplefilter("error")
import ctypes.util
from threadpoolctl import ThreadpoolController, threadpool_info, threadpool_limits
out = {"info": threadpool_info()}
limits = threadpool_limits(limits=1, user_api="blas")
with limits:
    out["inside"] = threadpool_info()
out["left"] = True
out["openmp"] = ThreadpoolController().select(user_api="openmp").info()
out["dllist"] = ctypes.util.dllist()
print(json.dumps(out))
"""


def test_threadpoolctl_finds_no_native_thread_pools(artifacts_ready: Path) -> None:
    """`ctypes.util.dllist()` answers `[]`, the truth for one statically linked program, so
    threadpoolctl lists no library, enters and leaves a limit and selects nothing, with every
    warning an error."""
    want = {"dllist": [], "info": [], "inside": [], "left": True, "openmp": []}
    assert python_json(THREADPOOLS) == want


FPDF_REPLACE = """
import sys
sys.path.append("/mine")
import fpdf.enums
sys.path.remove("/mine")
sys.path.insert(0, "/mine")
for name in [n for n in sys.modules if n == "fpdf" or n.startswith("fpdf.")]:
    del sys.modules[name]
import fpdf
print(fpdf.WHICH, fpdf.__file__)
"""


def test_a_program_may_use_its_own_fpdf2(artifacts_ready: Path, tmp_path: Path) -> None:
    """fpdf2 is LGPL-3.0, so a program may use a modified copy in the set's place: an fpdf package
    in a folder the program puts ahead of the archive is the one imported, even after the
    archive's was. Without it, fpdf comes from the archive."""
    assert (
        printed(python("import fpdf\nprint(fpdf.__file__)")) == f"{STDLIB_ZIP}/fpdf/__init__.pyc\n"
    )
    (tmp_path / "fpdf").mkdir()
    (tmp_path / "fpdf" / "__init__.py").write_text("WHICH = 'mine'\n")
    done = python(FPDF_REPLACE, grants=[wasiverse.Grant(str(tmp_path), "/mine")])
    assert printed(done) == "mine /mine/fpdf/__init__.py\n"


HOLIDAYS_LANGUAGES = """
import json
from datetime import date
import holidays
day = date(2026, 1, 1)
names = {lang: holidays.DE(years=2026, language=lang).get(day) for lang in ("en_US", "uk", "th")}
names["default"] = holidays.DE(years=2026).get(day)
print(json.dumps(names, ensure_ascii=False))
"""


def test_holidays_reads_its_translations_from_the_archive(artifacts_ready: Path) -> None:
    """Germany's New Year's Day is named as natively in American English, Ukrainian and Thai, and,
    with no language named, in the language the run's LANGUAGE gives."""
    assert python_json(HOLIDAYS_LANGUAGES, env={"LANGUAGE": "uk"}) == {
        "en_US": "New Year's Day",
        "uk": "Новий рік",
        "th": "วันขึ้นปีใหม่",
        "default": "Новий рік",
    }


FINDINGS = """
import json
findings = []

def attempt(label, call):
    try:
        call()
    except Exception as e:
        # jinja2's TemplateNotFound quotes the archive's path; its name says what failed.
        detail = e.name if type(e).__name__ == "TemplateNotFound" else str(e)
        findings.append(f"{label}: {type(e).__name__}: {detail}")
"""

STYLER = (
    FINDINGS
    + """
import pandas as pd
df = pd.DataFrame({"a": [1, 2], "b": [0.5, 1.5]})
attempt("df.style.to_html()", lambda: df.style.to_html())
attempt("df.to_latex()", lambda: df.to_latex())
attempt("df.style.to_string()", lambda: df.style.to_string())
attempt("df.style.to_typst()", lambda: df.style.to_typst())

def custom():
    from pandas.io.formats.style import Styler
    Mine = Styler.from_custom_template("/data", html_table="mine.tpl")
    if "<p>mine</p>" not in Mine(df).to_html():
        raise AssertionError("the custom template did not render")

attempt("from_custom_template", custom)

def loader():
    from pandas.io.formats.style_render import StylerRenderer
    name = type(StylerRenderer.loader).__name__
    if name != "PackageLoader":
        raise AssertionError(f"the loader is {name}")

attempt("StylerRenderer", loader)
print(json.dumps(findings))
"""
)
MINE = b'{% extends "html_table.tpl" %}{% block table %}<p>mine</p>{{ super() }}{% endblock %}'


def test_pandas_styler_renders_from_the_archive(artifacts_ready: Path, tmp_path: Path) -> None:
    """pandas' Styler loads its templates from the archive through jinja2's PackageLoader: to
    HTML, text and Typst, `df.to_latex()`, and a custom template in a granted folder that extends
    one of pandas' own."""
    (tmp_path / "mine.tpl").write_bytes(MINE)
    assert python_json(STYLER, grants=[wasiverse.Grant(str(tmp_path), "/data")]) == []


ATLAS = (
    FINDINGS
    + """
import networkx as nx
attempt("nx.graph_atlas(100)", lambda: nx.graph_atlas(100))
attempt("nx.graph_atlas_g()", lambda: nx.graph_atlas_g())
print(json.dumps(findings))
"""
)


def test_networkx_reads_its_graph_atlas_from_the_archive(artifacts_ready: Path) -> None:
    """networkx opens its compressed graph atlas from the archive and decompresses it."""
    assert python_json(ATLAS) == []


REPORTLAB = """
import io, json, zipfile
out = {}
try:
    import _rl_accel
    out["_rl_accel"] = "imported"
except ModuleNotFoundError:
    out["_rl_accel"] = "ModuleNotFoundError"
from reportlab.lib import rl_accel
out["c funcs"] = sorted(rl_accel._c_funcs)
out["py funcs"] = sorted(rl_accel._py_funcs)
from reportlab.graphics import renderPM
from reportlab.graphics.shapes import Drawing
try:
    renderPM.drawToString(Drawing(10, 10), fmt="PNG")
    out["renderPM"] = "drew"
except Exception as e:
    out["renderPM"] = [type(e).__name__, "rlPyCairo" in str(e)]
with zipfile.ZipFile("/usr/local/lib/python315.zip") as z:
    out["font members"] = [n for n in z.namelist() if n.startswith("reportlab/fonts/")]
from reportlab.pdfbase.ttfonts import TTFError, TTFont
try:
    TTFont("Vera", "Vera.ttf")
    out["Vera"] = "registered"
except TTFError:
    out["Vera"] = "TTFError"
try:
    from reportlab.graphics.barcode import qr
    out["qr"] = "imported"
except ModuleNotFoundError:
    out["qr"] = "ModuleNotFoundError"
from reportlab.pdfgen import canvas
buf = io.BytesIO()
c = canvas.Canvas(buf, invariant=1)
c.drawString(72, 72, "pure")
c.save()
out["pdf"] = buf.getvalue()[:5].decode()
print(json.dumps(out))
"""
RL_ACCEL = [
    "add32",
    "asciiBase85Decode",
    "asciiBase85Encode",
    "calcChecksum",
    "escapePDF",
    "fp_str",
    "hex32",
    "instanceStringWidthT1",
    "instanceStringWidthTTF",
    "sameFrag",
    "unicode2T1",
]


def test_reportlab_runs_its_pure_python_paths(artifacts_ready: Path) -> None:
    """reportlab runs without `_rl_accel` (all eleven of its functions are the Python ones), has
    no bitmap renderer (renderPM needs rlPyCairo), carries none of its own fonts (its bundled
    `Vera.ttf` raises TTFError), has no barcode modules, and writes a PDF in memory."""
    assert python_json(REPORTLAB) == {
        "_rl_accel": "ModuleNotFoundError",
        "c funcs": [],
        "py funcs": RL_ACCEL,
        "renderPM": ["RenderPMError", True],
        "font members": [],
        "Vera": "TTFError",
        "qr": "ModuleNotFoundError",
        "pdf": "%PDF-",
    }


SCIPY_PATHS = """
import json
import seaborn, seaborn.matrix, seaborn._statistics
print(json.dumps({
    "matrix._no_scipy": seaborn.matrix._no_scipy,
    "_statistics._no_scipy": seaborn._statistics._no_scipy,
    "gaussian_kde": seaborn._statistics.gaussian_kde.__module__,
}))
"""


def test_seaborn_takes_scipys_paths(artifacts_ready: Path) -> None:
    """seaborn uses scipy, not its own copies: it catches only ImportError, so a scipy that failed
    to import would leave it on its copies without a word."""
    got = python_json(SCIPY_PATHS, root=True, env=MPL_ENV)
    assert got["matrix._no_scipy"] is False and got["_statistics._no_scipy"] is False, got
    assert got["gaussian_kde"].startswith("scipy."), got


# The office packages' template sites, each called as the package calls it. A site that returns a
# path is opened, so the check reads what the package would read; each result is hashed. A
# template parsed by `parse_from_template` is compared with the archive's member parsed by
# `parse_xml`; an icon by the image an OLE object adds. Then a document and a deck are made from
# the defaults and saved in memory.
OFFICE = """
import hashlib, io, json, zipfile
from lxml import etree
import docx, pptx
from docx import api as docx_api
from docx.parts.comments import CommentsPart
from docx.parts.hdrftr import FooterPart, HeaderPart
from docx.parts.settings import SettingsPart
from docx.parts.styles import StylesPart
from pptx import api as pptx_api
from pptx.enum.shapes import PROG_ID
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml import parse_from_template, parse_xml
from pptx.util import Inches

def digest(call):
    try:
        got = call()
        if isinstance(got, str):
            with open(got, "rb") as f:
                got = f.read()
        elif not isinstance(got, bytes):
            got = got.read()
        return hashlib.sha256(got).hexdigest()
    except Exception as e:
        return type(e).__name__

def icon(prog_id):
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    slide.shapes.add_ole_object(io.BytesIO(b"object"), prog_id, Inches(1), Inches(1))
    (blob,) = [r.target_part.blob for r in slide.part.rels.values() if r.reltype == RT.IMAGE]
    return blob

def saved(make):
    try:
        out = io.BytesIO()
        make().save(out)
        return out.getvalue()[:2].decode()
    except Exception as e:
        return type(e).__name__

def document():
    d = docx.Document()
    d.add_paragraph("body")
    d.sections[0].header.paragraphs[0].text = "header"
    d.sections[0].footer.paragraphs[0].text = "footer"
    d.add_comment(d.paragraphs[0].runs, text="a comment", author="a reviewer")
    return d

def deck():
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[0])
    slide.notes_slide.notes_text_frame.text = "notes"
    return prs

sites = {
    "docx/templates/default.docx": lambda: docx_api._default_docx_path(),
    "docx/templates/default-settings.xml": SettingsPart._default_settings_xml,
    "docx/templates/default-styles.xml": StylesPart._default_styles_xml,
    "docx/templates/default-comments.xml": CommentsPart._default_comments_xml,
    "docx/templates/default-footer.xml": FooterPart._default_footer_xml,
    "docx/templates/default-header.xml": HeaderPart._default_header_xml,
    "pptx/templates/default.pptx": lambda: pptx_api._default_pptx_path(),
    "pptx/templates/generic-icon.emf": lambda: icon("Foo.Bar.18"),
    "pptx/templates/docx-icon.emf": lambda: icon(PROG_ID.DOCX),
    "pptx/templates/pptx-icon.emf": lambda: icon(PROG_ID.PPTX),
    "pptx/templates/xlsx-icon.emf": lambda: icon(PROG_ID.XLSX),
}
out = {"files": [docx.__file__, pptx.__file__]}
out["sites"] = {member: digest(call) for member, call in sites.items()}
out["parsed"] = {}
with zipfile.ZipFile("/usr/local/lib/python315.zip") as z:
    for name in ("theme", "notesMaster", "notes"):
        member = parse_xml(z.read(f"pptx/templates/{name}.xml"))
        out["parsed"][name] = [
            digest(lambda: etree.tostring(parse_from_template(name))),
            digest(lambda: etree.tostring(member)),
        ]
out["saved"] = {"docx": saved(document), "pptx": saved(deck)}
print(json.dumps(out))
"""
OFFICE_MEMBERS = (
    "docx/templates/default.docx",
    "docx/templates/default-settings.xml",
    "docx/templates/default-styles.xml",
    "docx/templates/default-comments.xml",
    "docx/templates/default-footer.xml",
    "docx/templates/default-header.xml",
    "pptx/templates/default.pptx",
    "pptx/templates/generic-icon.emf",
    "pptx/templates/docx-icon.emf",
    "pptx/templates/pptx-icon.emf",
    "pptx/templates/xlsx-icon.emf",
)


def test_word_and_powerpoint_templates_read_from_the_archive(artifacts_ready: Path) -> None:
    """python-docx's and python-pptx's template sites each read the bytes the archive holds (the
    three XML templates parse to the archive member's tree, and each OLE object's default icon is
    the archive's), and a document and a deck made from the defaults save in memory, with nothing
    writable."""
    got = python_json(OFFICE)
    assert all(f.startswith(STDLIB_ZIP + "/") for f in got["files"]), got["files"]
    with zipfile.ZipFile(TEST_ARTIFACTS_DIR / "python-stdlib.zip") as z:
        want = {m: hashlib.sha256(z.read(m)).hexdigest() for m in OFFICE_MEMBERS}
    assert got["sites"] == want
    assert sorted(got["parsed"]) == ["notes", "notesMaster", "theme"]
    for name, (template, member) in got["parsed"].items():
        assert len(template) == 64 and template == member, (name, template, member)
    assert got["saved"] == {"docx": "PK", "pptx": "PK"}


SKLEARN_FILES = """
import json
from sklearn import datasets
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.utils import all_estimators, estimator_html_repr
names = ("iris", "digits", "diabetes", "breast_cancer", "wine", "linnerud")
loaded = {n: getattr(datasets, f"load_{n}")() for n in names}
html = estimator_html_repr(make_pipeline(StandardScaler(), LogisticRegression()))
print(json.dumps({
    "shapes": {n: list(b.data.shape) for n, b in loaded.items()},
    "descr": sorted(n for n, b in loaded.items() if b.DESCR.startswith(".. _")),
    "css": "--sklearn-color-unfitted-level-0: #fff5e6;" in html,
    "estimators": len(all_estimators()),
}))
"""


def test_scikit_learn_reads_its_datasets_and_style_sheet(artifacts_ready: Path) -> None:
    """The six bundled loaders give native's shapes and descriptions; the HTML view of an
    estimator holds its style sheet; `all_estimators()` finds native's 208."""
    shapes = {
        "iris": [150, 4],
        "digits": [1797, 64],
        "diabetes": [442, 10],
        "breast_cancer": [569, 30],
        "wine": [178, 13],
        "linnerud": [20, 3],
    }
    want = {"shapes": shapes, "descr": sorted(shapes), "css": True, "estimators": 208}
    assert python_json(SKLEARN_FILES, **HEAVY) == want


SKLEARN_THREADS = """
import json, warnings
warnings.simplefilter("error")
import joblib
import numpy as np
from threadpoolctl import threadpool_info
from sklearn.cluster import KMeans
from sklearn.datasets import load_iris
from sklearn.ensemble import RandomForestClassifier
from sklearn.utils._openmp_helpers import _openmp_effective_n_threads, _openmp_parallelism_enabled
X, y = load_iris(return_X_y=True)
every = RandomForestClassifier(n_estimators=10, random_state=0, n_jobs=-1).fit(X, y)
one = RandomForestClassifier(n_estimators=10, random_state=0, n_jobs=1).fit(X, y)
km = KMeans(n_clusters=3, n_init=1, random_state=0).fit(X)
print(json.dumps({
    "openmp": _openmp_parallelism_enabled(),
    "n_threads": _openmp_effective_n_threads(-1),
    "n_jobs": joblib.effective_n_jobs(-1),
    "same": np.array_equal(every.predict_proba(X), one.predict_proba(X)),
    "pools": threadpool_info(),
    "clusters": len(set(km.labels_.tolist())),
}))
"""


def test_scikit_learn_runs_without_threads(artifacts_ready: Path) -> None:
    """With every warning an error, scikit-learn says OpenMP is off and resolves every thread
    count to 1; joblib's `n_jobs=-1` is 1, so a forest fitted with it predicts what `n_jobs=1`
    predicts; threadpoolctl finds no pool; a KMeans fit returns."""
    want = {"openmp": False, "n_threads": 1, "n_jobs": 1, "same": True, "pools": [], "clusters": 3}
    assert python_json(SKLEARN_THREADS, **HEAVY) == want


SM_SHAPES = {  # native statsmodels' shapes
    "anes96": [944, 11],
    "co2": [2284, 1],
    "danish_data": [55, 5],
    "elec_equip": [257, 1],
    "elnino": [61, 13],
    "engel": [235, 2],
    "grunfeld": [220, 5],
    "longley": [16, 7],
    "macrodata": [203, 14],
    "modechoice": [840, 9],
    "nile": [100, 2],
    "randhie": [20190, 10],
    "stackloss": [21, 4],
    "statecrime": [51, 7],
    "strikes": [62, 2],
    "sunspots": [309, 2],
}
SM_DATASETS = """
import importlib, json
names = (
    "anes96 co2 danish_data elec_equip elnino engel grunfeld longley macrodata modechoice nile "
    "randhie stackloss statecrime strikes sunspots"
).split()
shapes = {}
for n in names:
    shapes[n] = list(importlib.import_module(f"statsmodels.datasets.{n}").load_pandas().data.shape)
print(json.dumps({"shapes": shapes}))
"""


def test_statsmodels_reads_its_datasets_from_the_archive(artifacts_ready: Path) -> None:
    """Each of the sixteen public-domain datasets loads with native's shape."""
    assert python_json(SM_DATASETS, **HEAVY) == {"shapes": SM_SHAPES}


SM_LEFT_OUT = (
    "cancer ccard china_smoking committee copper cpunish fair fertility heart interest_inflation "
    "scotland spector star98"
).split()
SM_LEFT = """
import importlib, json
import statsmodels.api as sm
names = (
    "cancer ccard china_smoking committee copper cpunish fair fertility heart interest_inflation "
    "scotland spector star98"
).split()
raised = {}
for n in names:
    try:
        importlib.import_module(f"statsmodels.datasets.{n}").load_pandas()
        raised[n] = None
    except Exception as e:
        raised[n] = type(e).__name__
print(json.dumps({"api": sm.OLS.__name__, "raised": raised}))
"""


def test_statsmodels_left_out_datasets_say_so(artifacts_ready: Path) -> None:
    """`import statsmodels.api` works, and each of the thirteen datasets whose terms kept their
    files out of the set raises FileNotFoundError."""
    want = {"api": "OLS", "raised": dict.fromkeys(SM_LEFT_OUT, "FileNotFoundError")}
    assert python_json(SM_LEFT, **HEAVY) == want


SM_FORMULAS = """
import json
import numpy as np
import pandas as pd
import formulaic, patsy, wrapt.__wrapt__
frame = pd.DataFrame({
    "y": [1.0, 2.5, 2.0, 4.5, 5.0, 6.5],
    "x": [0.5, 1.0, 1.5, 2.0, 2.5, 3.0],
    "g": ["a", "b", "c", "a", "b", "c"],
})
mm = formulaic.model_matrix("y ~ x + C(g)", frame)
_, px = patsy.dmatrices("y ~ x + C(g)", frame, return_type="dataframe")
fx = mm.rhs
same = sorted(fx.columns) == sorted(px.columns) and all(
    np.array_equal(np.asarray(fx[c], dtype=float), np.asarray(px[c], dtype=float))
    for c in px.columns
)
print(json.dumps({
    "c_extension": wrapt.__wrapt__._using_c_extension,
    "columns": sorted(px.columns),
    "same": same,
}))
"""


def test_the_formula_engines_agree_in_pure_python(artifacts_ready: Path) -> None:
    """wrapt runs its pure-Python classes, and formulaic's model matrix for `y ~ x + C(g)` has
    patsy's columns with the same values."""
    assert python_json(SM_FORMULAS, **HEAVY) == {
        "c_extension": False,
        "columns": ["C(g)[T.b]", "C(g)[T.c]", "Intercept", "x"],
        "same": True,
    }


# A one-page PDF, and the same page encrypted with AES-256, whose password check itself runs AES,
# made in the program; nothing is granted.
PDF_PAGES = """
import io, json, sys
import pdfplumber
from pdfminer.high_level import extract_text
out = {"files": [pdfplumber.__file__, sys.modules["pdfminer"].__file__],
       "cryptography": "cryptography" in sys.modules}

def pdf(objs, trailer=b""):
    data = bytearray(b"%PDF-1.7\\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(data))
        data += b"%d 0 obj\\n" % i + o + b"\\nendobj\\n"
    xref = len(data)
    data += b"xref\\n0 %d\\n0000000000 65535 f \\n" % (len(objs) + 1)
    for o in offsets:
        data += b"%010d 00000 n \\n" % o
    tail = b"trailer\\n<< /Size %d /Root 1 0 R%s >>\\nstartxref\\n%d\\n%%%%EOF\\n"
    return bytes(data + tail % (len(objs) + 1, trailer, xref))

def zeros(n):
    return b"<" + b"00" * n + b">"

PAGE = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 100] >>"]
AES = (b"<< /Filter /Standard /V 5 /R 6 /Length 256 /P -4 /O " + zeros(48) + b" /U " + zeros(48)
       + b" /OE " + zeros(32) + b" /UE " + zeros(32) + b" /Perms " + zeros(16)
       + b" /CF << /StdCF << /CFM /AESV3 /AuthEvent /DocOpen /Length 32 >> >>"
       + b" /StmF /StdCF /StrF /StdCF >>")
locked = pdf(PAGE + [AES], b" /Encrypt 4 0 R /ID [" + zeros(16) + b" " + zeros(16) + b"]")
with pdfplumber.open(io.BytesIO(pdf(PAGE))) as p:
    page = p.pages[0]
    out["plain"] = [len(p.pages), page.width, page.height]
    try:
        page.to_image()
    except Exception as e:
        out["to_image"] = [type(e).__name__, getattr(e, "name", None)]
out["cryptography after a plain file"] = "cryptography" in sys.modules
try:
    pdfplumber.open(io.BytesIO(locked))
except Exception as e:
    cause = e.args[0] if e.args else None
    out["aes"] = [type(e).__name__, type(cause).__name__, getattr(cause, "name", None)]
try:
    extract_text(io.BytesIO(locked))
except Exception as e:
    out["aes, pdfminer"] = [type(e).__name__, getattr(e, "name", None)]
print(json.dumps(out))
"""


def test_pdfplumber_needs_cryptography_only_for_aes(artifacts_ready: Path) -> None:
    """pdfplumber and pdfminer.six import from the archive without cryptography, which the set
    does not carry, and read a plain file; a file encrypted with AES raises ModuleNotFoundError
    naming it, and a page image names pypdfium2, not carried either. The archive holds none of
    pdfminer's CJK character maps."""
    got = python_json(PDF_PAGES)
    assert all(f.startswith(STDLIB_ZIP + "/") for f in got.pop("files")), got
    assert got == {
        "cryptography": False,
        "plain": [1, 200, 100],
        "to_image": ["ModuleNotFoundError", "pypdfium2"],
        "cryptography after a plain file": False,
        "aes": ["PdfminerException", "ModuleNotFoundError", "cryptography"],
        "aes, pdfminer": ["ModuleNotFoundError", "cryptography"],
    }
    assert [n for n in _archive_names() if n.startswith("pdfminer/cmap/")] == []


NETCDF_FILE = """
import json, os
import numpy as np
import xarray as xr
os.makedirs("/work", exist_ok=True)
ds = xr.Dataset({"a": ("x", np.arange(3.0))}, coords={"x": [10.0, 20.0, 30.0]}, attrs={"t": "u"})
ds.to_netcdf("/work/a.nc")
out = {}
try:
    xr.open_dataset("/work/a.nc").load()
    out["by path"] = "read"
except OSError as e:
    out["by path"] = str(e)
with xr.open_dataset("/work/a.nc", mmap=False) as read:
    out["mmap=False"] = read.load().identical(ds)
with open("/work/a.nc", "rb") as f, xr.open_dataset(f) as read:
    out["an open file"] = read.load().identical(ds)
print(json.dumps(out))
"""


def test_xarray_reads_netcdf3_files_without_a_memory_map(artifacts_ready: Path) -> None:
    """A netCDF3 file written to a folder reads back identical with `mmap=False` and through an
    open file; opened by its path alone it raises OSError naming mmap, which the program lacks."""
    assert python_json(NETCDF_FILE, root=True) == {
        "by path": "mmap is unavailable on wasm32-wasi",
        "mmap=False": True,
        "an open file": True,
    }


PLOTLY_ZIP = """
import json, sys, zipfile
import plotly, plotly.graph_objects as go
out = {"file": plotly.__file__}
try:
    go.FigureWidget()
except ImportError as e:
    out["FigureWidget"] = ["ImportError", "anywidget" in str(e)]
with zipfile.ZipFile("/usr/local/lib/python315.zip") as z:
    names = z.namelist()
out["left out"] = sorted(
    n for n in names if n.startswith("plotly/labextension/") or n.endswith("widgetbundle.js")
)
out["kept"] = sorted(
    n for n in ("plotly/validators/_validators.json", "plotly/package_data/plotly.min.js")
    if n in names
)
print(json.dumps(out))
"""


def test_plotly_reads_its_data_from_the_archive(artifacts_ready: Path) -> None:
    """plotly imports from the archive with its validators' table and plotly.js beside it, and
    without its notebook widget's parts, so FigureWidget raises ImportError naming anywidget."""
    got = python_json(PLOTLY_ZIP)
    assert got.pop("file").startswith(STDLIB_ZIP + "/"), got
    assert got == {
        "FigureWidget": ["ImportError", True],
        "left out": [],
        "kept": ["plotly/package_data/plotly.min.js", "plotly/validators/_validators.json"],
    }
