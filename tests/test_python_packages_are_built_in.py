"""The `python` program carries its packages: each compiled module is built into the program under
its own import name, each distribution's metadata is in its standard library archive at the
version `wasiverse.packages` lists, and a run starts with none of them imported.
"""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path

import pytest
import wasiverse

from tests._fixtures import TEST_ARTIFACTS_DIR, _wasiverse_test_env, artifacts_ready
from tests._python_program_cases import (
    MPL_ENV,
    STDLIB_ZIP,
    describe,
    package_versions,
    printed,
    python,
    python_json,
)

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


def _manifest_versions() -> dict[str, str]:
    """The versions the set's MANIFEST records for each package and C library it was built from."""
    out: dict[str, str] = {}
    for line in (TEST_ARTIFACTS_DIR / "MANIFEST").read_text("utf-8").splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "package":
            out[parts[1]] = parts[2]
    return out


def test_no_cpython_test_module_is_built_in(artifacts_ready: Path) -> None:
    """CPython's `_test*` and `xx*` modules are its test scaffolding, not part of the program."""
    code = (
        "import sys\n"
        "print([m for m in sys.builtin_module_names if m.startswith(('_test', 'xx', '_xx'))])\n"
    )
    assert printed(python(code)) == "[]\n"


def test_a_missing_stdlib_module_says_why(artifacts_ready: Path) -> None:
    """A standard-library module this platform lacks fails with CPython's own reason, as native
    CPython's does, not a bare "was not found"."""
    code = (
        "import traceback\n"
        "try:\n"
        "    import _tkinter\n"
        "except ModuleNotFoundError as e:\n"
        "    print(traceback.format_exception_only(e)[-1].strip())\n"
    )
    want = "ModuleNotFoundError: Unsupported platform for standard library module '_tkinter'\n"
    assert printed(python(code)) == want


def test_the_compression_and_sqlite_modules_are_built_in(artifacts_ready: Path) -> None:
    """zlib, bz2, lzma, sqlite3 and zstd's C modules are built into the program."""
    code = (
        "import sys\n"
        "want = ('zlib', '_bz2', '_lzma', '_sqlite3', '_zstd')\n"
        "print([m for m in want if m not in sys.builtin_module_names])\n"
    )
    assert printed(python(code)) == "[]\n"


# Each dotted built-in module, imported by its name, reports that name: a compiled module built
# into the program keeps its package, so pickle and every `__module__` find it as natively.
# scipy, scikit-learn and statsmodels each run apart: importing every module of each takes long.
DOTTED_NAMES = """
import importlib, json, sys
own = ("scipy", "sklearn", "statsmodels")
pkg = sys.argv[1]
dotted = sorted(
    n for n in sys.builtin_module_names
    if "." in n and ((n.split(".")[0] == pkg) if pkg in own else n.split(".")[0] not in own)
)
wrong = []
for n in dotted:
    try:
        got = importlib.import_module(n).__name__
    except Exception as e:
        got = f"import {type(e).__name__}"
    if got != n:
        wrong.append([n, got])
print(json.dumps({"dotted": dotted, "wrong": wrong}))
"""
# What native scipy itself gives: `_uarray`'s module definition names it `uarray._uarray`.
SCIPY_NATIVE = {"scipy._lib._uarray._uarray": "uarray._uarray"}
HEAVY = {"timeout_s": None, "max_file_calls": None, "max_fuel": 80 * 10**9}


def test_dotted_built_in_modules_keep_their_import_names(artifacts_ready: Path) -> None:
    """Every dotted built-in module outside scipy, scikit-learn and statsmodels; Matplotlib's
    among them imports with a writable folder for its cache."""
    got = python_json(DOTTED_NAMES, "rest", root=True, env=MPL_ENV, **HEAVY)
    assert got["dotted"], got
    assert got["wrong"] == [], f"{got['wrong']} (of {len(got['dotted'])} dotted built-ins)"


def test_scipys_built_in_modules_keep_their_import_names(artifacts_ready: Path) -> None:
    got = python_json(DOTTED_NAMES, "scipy", **HEAVY)
    assert got["dotted"], got
    wrong = [w for w in got["wrong"] if SCIPY_NATIVE.get(w[0]) != w[1]]
    assert wrong == [], f"{wrong} (of {len(got['dotted'])} dotted built-ins)"


# The modules whose init functions the build renames, which must still be found by their names.
SKLEARN_RENAMED = (
    "sklearn._cyutility",
    "sklearn.ensemble._hist_gradient_boosting._gradient_boosting",
    "sklearn.cluster._hdbscan._tree",
    "sklearn.manifold._utils",
    "sklearn.utils._random",
)
STATSMODELS_RENAMED = (
    "statsmodels.tsa.statespace._tools",
    "statsmodels.tsa.statespace._smoothers._conventional",
    "statsmodels.tsa.statespace._smoothers._univariate",
    "statsmodels.tsa.statespace._smoothers._univariate_diffuse",
)


@pytest.mark.parametrize(
    ("package", "count", "renamed"),
    [("sklearn", 69, SKLEARN_RENAMED), ("statsmodels", 26, STATSMODELS_RENAMED)],
)
def test_each_compiled_module_of_a_package_is_built_in(
    artifacts_ready: Path, package: str, count: int, renamed: tuple[str, ...]
) -> None:
    """All 69 of scikit-learn's compiled modules and all 26 of statsmodels' are built in, each
    importing under its dotted name, the renamed ones among them."""
    got = python_json(DOTTED_NAMES, package, **HEAVY)
    assert len(got["dotted"]) == count, got["dotted"]
    assert set(renamed) <= set(got["dotted"]), got["dotted"]
    assert got["wrong"] == [], got["wrong"]


def test_numpy_and_pandas_are_built_in_at_the_listed_versions(artifacts_ready: Path) -> None:
    code = (
        "import numpy, pandas, numpy._core._multiarray_umath as m\n"
        "print(numpy.__version__, pandas.__version__, m.__spec__.origin)\n"
    )
    v = package_versions()
    assert printed(python(code)) == f"{v['numpy']} {v['pandas']} built-in\n"


def test_regex_is_built_in_at_the_listed_version(artifacts_ready: Path) -> None:
    code = (
        "import json, sys\nimport regex\n"
        "print(json.dumps({'builtin': 'regex._regex' in sys.builtin_module_names,"
        " 'regex': regex.__version__}))\n"
    )
    want = {"builtin": True, "regex": package_versions()["regex"]}
    assert python_json(code) == want


LXML = """
import json, sys
import lxml
from lxml import etree, objectify
dotted = lambda t: ".".join(map(str, t))
print(json.dumps({
    "builtin": [m for m in ("lxml.etree", "lxml.objectify") if m in sys.builtin_module_names],
    "lxml": lxml.__version__,
    "libxml2": dotted(etree.LIBXML_VERSION),
    "libxslt": dotted(etree.LIBXSLT_VERSION),
    "features": sorted(etree.LIBXML_FEATURES & {"iconv", "schematron", "zlib", "thread"}),
}))
"""


def test_lxml_is_built_in_over_the_sets_libxml2_and_libxslt(artifacts_ready: Path) -> None:
    """lxml's two compiled modules are built in, at the listed version, over the libxml2 and
    libxslt the set was built from; libxml2 converts encodings through the C library's iconv and
    keeps Schematron, and has no zlib and no threads."""
    built = _manifest_versions()
    assert python_json(LXML) == {
        "builtin": ["lxml.etree", "lxml.objectify"],
        "lxml": package_versions()["lxml"],
        "libxml2": built.get("libxml2"),
        "libxslt": built.get("libxslt"),
        "features": ["iconv", "schematron"],
    }


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


# Every distribution the set carries.
DISTRIBUTIONS = (
    "altair annotated-types attrs beautifulsoup4 branca cairocffi cairosvg charset-normalizer "
    "cloudpickle contourpy cssselect2 cycler defusedxml drawsvg et-xmlfile faker folium fonttools "
    "formulaic fpdf2 holidays html5lib icalendar imageio interface-meta jinja2 joblib jsonschema "
    "jsonschema-specifications kiwisolver lxml markdown-it-py markupsafe matplotlib mdurl "
    "more-itertools mpmath narwhals networkx numpy openpyxl packaging pandas patsy pdfminer-six "
    "pdfplumber pillow plotly pydantic pydantic-core pygments pyparsing pypdf python-barcode "
    "python-calamine python-dateutil python-docx python-pptx pytz pyyaml qrcode-artistic "
    "referencing regex reportlab rich rpds-py scikit-learn scipy seaborn segno six soupsieve "
    "statsmodels sympy tabulate threadpoolctl tinycss2 tomli-w toolz tqdm typing-extensions "
    "typing-inspection tzdata webencodings wrapt xarray xlrd xlsxwriter xmltodict xyzservices"
).split()

METADATA = """
import json, re
import importlib.metadata as md
import numpy, pandas
dists = sorted(
    (re.sub(r"[-_.]+", "-", d.metadata["Name"]).lower(), d.version) for d in md.distributions()
)
print(json.dumps({
    "version": [md.version("numpy"), md.version("pandas")],
    "__version__": [numpy.__version__, pandas.__version__],
    "distributions": dists,
    "files": md.files("numpy"),
}))
"""


def test_each_distribution_carries_its_metadata(artifacts_ready: Path) -> None:
    """`importlib.metadata` finds every distribution at the version `packages` lists, so a package
    that asks for its own version gets it. `files()` is None: the archive keeps each
    distribution's METADATA and entry points but no RECORD, which would list sources it does not
    hold."""
    got = python_json(METADATA)
    listed = {_normal(name): version for name, version in package_versions().items()}
    assert got["version"] == [listed["numpy"], listed["pandas"]]
    assert got["__version__"] == got["version"]
    assert got["distributions"] == [[name, listed.get(name)] for name in DISTRIBUTIONS]
    assert got["files"] is None


PACKAGES = """
import importlib.metadata as md, importlib.util, json, re
owners = md.packages_distributions()
rows, unfound = [], []
for d in md.distributions():
    name = d.metadata["Name"]
    names = sorted(n for n, dists in owners.items() if name in dists)
    unfound += [n for n in names if importlib.util.find_spec(n) is None]
    rows.append([name, d.version, names])
rows.sort(key=lambda r: (re.sub(r"[-_.]+", "-", r[0]).lower(), r[0], r[1]))
print(json.dumps({"packages": rows, "unfound": unfound}))
"""


def test_packages_lists_what_the_program_finds(artifacts_ready: Path) -> None:
    """`wasiverse.packages("python")`, read without starting Python, equals the program's own
    `importlib.metadata`: each distribution's name, version and import names. Every package has a
    name to import, and the program finds each one without importing it."""
    got = python_json(PACKAGES)
    host = [[p.name, p.version, list(p.imports)] for p in wasiverse.packages("python")]
    assert host == got["packages"]
    assert [p[0] for p in host if not p[2]] == []
    assert got["unfound"] == []


# The archive's top-level names no package claims: the program's own modules.
UNOWNED_NAMES = {"host", "reportlab_mods", "reportlab_settings"}
# CPython's own modules outside `sys.stdlib_module_names`, and the program's own start modules.
CPYTHON_UNLISTED = ("__hello__", "__phello__", "_missing_stdlib_info")
PROGRAM_MODULES = ("__main__", "_reactor", "_zip_directory", "_zip_resources", "_host")


def _is_stdlib_or_programs(name: str, stdlib: set[str]) -> bool:
    return (
        name in stdlib
        or name in PROGRAM_MODULES
        or name in CPYTHON_UNLISTED
        or name.startswith("_sysconfigdata_")
    )


def _archive_package_names(stdlib: set[str]) -> set[str]:
    """The top-level names in the program's standard library archive that are not the standard
    library's: its packages."""
    tops = set()
    with zipfile.ZipFile(TEST_ARTIFACTS_DIR / "python-stdlib.zip") as z:
        for name in z.namelist():
            first, sep, _ = name.partition("/")
            if sep:
                if not first.endswith((".dist-info", ".egg-info")):
                    tops.add(first)
            elif first.endswith((".pyc", ".py")):
                tops.add(first.rsplit(".", 1)[0])
    return {t for t in tops if not _is_stdlib_or_programs(t, stdlib)}


def _stdlib_names() -> set[str]:
    return set(python_json("import json, sys; print(json.dumps(sorted(sys.stdlib_module_names)))"))


def test_every_package_in_the_archive_is_listed(artifacts_ready: Path) -> None:
    """Every top-level package in the program's archive is an import name `packages` lists, so
    nothing a program can import is missing from the list a model is given."""
    claimed = {n for p in wasiverse.packages("python") for n in p.imports}
    left = _archive_package_names(_stdlib_names()) - claimed
    assert left == UNOWNED_NAMES


# What a run holds at its start, read by the program's first statement.
START_PROBE = (
    "import sys\n"
    "mods = list(sys.modules)\n"
    "import json\n"
    "print(json.dumps({'modules': mods, 'stdlib': sorted(sys.stdlib_module_names)}))\n"
)
# The standard-library modules the program imports before a run, so a run does not pay for them.
PREIMPORT = tuple(
    """encodings io os sys json csv re _colorize _strptime _zip_resources argparse ast asyncio
    base64 bisect calendar cmath concurrent.futures configparser contextlib copy dataclasses
    datetime decimal difflib email.message email.policy enum fractions functools glob gzip
    hashlib heapq hmac html.parser http.client importlib.metadata importlib.resources
    importlib.resources._adapters inspect itertools linecache logging math numbers operator
    pathlib pickle pkgutil platform pprint queue random runpy secrets shutil signal sqlite3
    statistics string struct tarfile tempfile textwrap threading time tokenize tomllib
    traceback types typing unicodedata urllib.request uuid warnings weakref
    xml.etree.ElementTree zipfile zlib zoneinfo host._calls host.display""".split()
)


def test_a_run_starts_with_no_package_imported(artifacts_ready: Path) -> None:
    """A run starts with modules of the standard library, the program's own half of the tools, and
    no package: what a program did not import costs it nothing, and no package's state is shared
    from the start."""
    got = python_json(START_PROBE)
    stdlib = set(got["stdlib"])
    packages = _archive_package_names(stdlib)
    assert {"numpy", "pandas"} <= packages, "the archive's package names were not found"
    tops = {m.split(".", 1)[0] for m in got["modules"]} - {"host"}
    foreign = sorted(t for t in tops if not _is_stdlib_or_programs(t, stdlib))
    assert foreign == [], f"modules at the start that are not the standard library's: {foreign}"
    assert [n for n in PREIMPORT if n not in got["modules"]] == []


def test_the_debugging_tools_import(artifacts_ready: Path) -> None:
    """pdb, pydoc and doctest are in the archive with what they need."""
    assert printed(python("import pdb, pydoc, doctest; print('ok')")) == "ok\n"


ZIP_NAMES = """
import json, marshal, sys, zipfile
archive = next(p for p in sys.path if p.endswith(".zip"))
codes, bad = 0, []

def walk(code, want):
    global codes
    codes += 1
    if code.co_filename != want and len(bad) < 5:
        bad.append(f"{want}: {code.co_name} names {code.co_filename}")
    for c in code.co_consts:
        if hasattr(c, "co_filename"):
            walk(c, want)

with zipfile.ZipFile(archive) as z:
    names = [n for n in z.namelist() if n.endswith(".pyc")]
    for n in names:
        walk(marshal.loads(z.read(n)[16:]), archive + "/" + n[:-1])
print(json.dumps({"archive": archive, "pyc": len(names), "codes": codes, "bad": bad}))
"""


def test_every_compiled_module_names_its_place_in_the_archive(artifacts_ready: Path) -> None:
    """Every code object in every `.pyc` of the archive, nested ones too, names its file as the
    archive's path, a slash, and the member less its `c`, as an import from source in the archive
    names it, so tracebacks and warnings point where the module is."""
    got = python_json(ZIP_NAMES, timeout_s=None, max_file_calls=None)
    assert got["archive"] == STDLIB_ZIP and got["pyc"] > 1000 and got["bad"] == [], got


WARN = """import io, json, os, warnings; warnings.simplefilter("always")
import pandas as pd
with warnings.catch_warnings(record=True) as w:
    pd.read_csv(io.StringIO("a;b\\n1;2\\n"), sep=None)
code = pd.core.frame.DataFrame.__init__.__code__.co_filename
print(json.dumps({
    "warnings": [[x.category.__name__, x.filename, x.lineno] for x in w],
    "co_filename": code,
    "rule": os.path.dirname(pd.__file__) + "/core/frame.py",
}))
"""


def test_a_pandas_warning_names_the_callers_line(artifacts_ready: Path, tmp_path: Path) -> None:
    """A pandas warning points at the line of the program that called pandas, as natively: pandas
    skips its own frames by their file names, which name the archive."""
    (tmp_path / "warn.py").write_text(WARN)
    done = wasiverse.run(
        "python", ["/job/warn.py"], grants=[wasiverse.Grant(str(tmp_path), "/job")]
    )
    got = json.loads(printed(done))
    assert got["warnings"] == [["ParserWarning", "/job/warn.py", 4]], describe(done)
    assert got["co_filename"] == got["rule"], got
