"""Assemble the artifact directory: the two binaries, the stdlib zip, the
licence notices of everything inside, MANIFEST and SHA256SUMS, written to build/artifacts.new/ and
renamed to build/artifacts/ only when complete.

    assemble_artifacts.py <repository root>
"""

from __future__ import annotations

import ast
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

import line
from buildcheck.notices import RENAMED as NOTICE_NAMES
from litter import has_litter, is_litter

LINE = line.read()
PYTHON = LINE["PYTHON_VERSION"]
PACKAGES = {
    "numpy": "2.5.4",
    "pandas": "3.1.0",
    "zlib": "1.3.2",
    "bzip2": "1.0.8",
    "xz": "5.8.4",
    "sqlite-autoconf": "3540100",  # SQLite 3.54.1, named as its pin names it
    "zstd": "1.5.7",  # libzstd, linked into _zstd
    "python-dateutil": "2.9.0.post0",
    "tzdata": "2026.6",
    "six": "1.17.0",
    "regex": "2026.9.29",
    # matplotlib: the package, its compiled dependencies, the C libraries linked in, the
    # header-only C++ compiled in, and the pure packages in the zip. contourpy and qhull come last:
    # qhull is linked with matplotlib's _qhull.
    "matplotlib": "3.11.2",
    "pillow": "13.0.0",
    "kiwisolver": "1.5.1",
    "freetype": "2.14.3",
    "harfbuzz": "14.1.0",
    "sheenbidi": "3.0.0",
    "libraqm": "0.10.5",
    "pybind11": "3.1.0",
    "cppy": "1.3.1",
    "cycler": "0.12.1",
    "pyparsing": "3.3.3",
    "packaging": "26.3",
    "fonttools": "4.67.0",
    "contourpy": "1.4.0",
    "qhull": "8.0.2",
    # Pillow's JPEG codec, linked with Pillow's _imaging.
    "libjpeg-turbo": "3.2.0",
    # lxml: the package and its two C libraries, linked in.
    "libxml2": "2.15.4",
    "libxslt": "1.1.45",
    "lxml": "6.1.3",
    # tier A: thirty pure-Python distributions, in the order they were chosen in
    "openpyxl": "3.1.5",
    "et-xmlfile": "2.0.0",
    "xlsxwriter": "3.2.9",
    "xlrd": "2.0.2",
    "pypdf": "6.21.4",
    "beautifulsoup4": "4.15.0",
    "soupsieve": "4.1.1",
    "html5lib": "1.1",
    "webencodings": "0.6.1",
    "defusedxml": "0.7.1",
    "xmltodict": "1.0.4",
    "pyyaml": "6.0.3",
    "tomli-w": "1.2.0",
    "jinja2": "3.1.6",
    "markupsafe": "3.0.4",
    "tabulate": "0.10.0",
    "charset-normalizer": "3.5.2",
    "networkx": "3.7",
    "patsy": "1.0.3",
    "sympy": "1.14.0",
    "mpmath": "1.3.0",
    "attrs": "26.1.0",
    "more-itertools": "11.2.1",
    "toolz": "1.2.0",
    "tqdm": "4.70.1",
    "typing-extensions": "4.16.0",
    "joblib": "1.6.0",
    "cloudpickle": "3.1.2",
    "threadpoolctl": "3.7.0",
    "narwhals": "2.27.1",
    # scipy: the package, and OpenBLAS, whose C LAPACK is the LAPACK, linked in.
    "scipy": "1.18.1",
    "openblas": "0.3.34",
    # scikit-learn: the package, its bundled C and C++ (libsvm, liblinear, MurmurHash3)
    # and vendored Python, under its notice.
    "scikit-learn": "1.9.1",
    # seaborn and reportlab: pure Python, seaborn from its sdist, reportlab its wheel
    "seaborn": "0.13.2",
    "reportlab": "5.0.1",
    # statsmodels: the package, its bundled code and its public-domain datasets, under
    # its notice; its formula engine formulaic and formulaic's two requirements, pure wheels.
    "statsmodels": "0.15.0",
    "formulaic": "1.2.2",
    "interface-meta": "2.0.1",
    "wrapt": "2.5.2",
    # python-docx and python-pptx: pure Python, each from its sdist, so that its carried patch has
    # a tree to apply to
    "python-docx": "1.2.0",
    "python-pptx": "1.0.2",
    # pdfplumber, its pure wheel, and pdfminer.six, which it pins exactly, from its sdist with its
    # carried patch; xarray from its sdist, with the notices of the code it adapts
    "pdfplumber": "0.11.10",
    "pdfminer-six": "20260107",
    "xarray": "2026.9.0",
    # drawsvg, its pure wheel
    "drawsvg": "2.4.2",
    # SVG to PNG through cairo: its three C libraries, linked in; cffi's C backend, built in;
    # cairocffi and CairoSVG from their sdists; tinycss2, cssselect2 and imageio, pure wheels
    "pixman": "0.46.4",
    "libpng": "1.6.59",
    "cairo": "1.18.6",
    "cffi": "2.1.1",
    "cairocffi": "1.7.1",
    "cairosvg": "2.9.1",
    "tinycss2": "1.5.1",
    "cssselect2": "0.10.1",
    "imageio": "2.38.1",
    # plotly from its sdist with its carried patch; plotly.js and the code it bundles under its
    # notice
    "plotly": "7.1.0",
    # pytz; rich with markdown-it-py, mdurl and Pygments; Faker; xyzservices: their pure wheels.
    # folium and branca from their sdists, each with its carried patch
    "pytz": "2026.6",
    "rich": "15.0.0",
    "markdown-it-py": "4.3.0",
    "mdurl": "0.1.2",
    "pygments": "2.21.0",
    "faker": "40.54.0",
    "folium": "0.20.0",
    "branca": "0.8.2",
    "xyzservices": "2026.9.1",
    # Rust's standard library and PyO3, compiled into the one Rust library for pydantic-core,
    # rpds-py, python-calamine and the build's own probe module, _rust_probe.
    "rust-std": "1.100.0",
    "pyo3": "0.30.1",
    # pydantic: its Rust half, pydantic-core, compiled into the same library from its sdist; the
    # package itself and the two it imports beside typing-extensions, pure wheels
    "pydantic-core": "2.50.4",
    "annotated-types": "0.8.0",
    "typing-inspection": "0.4.5",
    "pydantic": "2.14.3",
    # jsonschema: rpds-py's persistent maps compiled into the same library from its sdist, with its
    # carried patches; referencing, jsonschema-specifications and jsonschema, pure wheels
    "rpds-py": "2026.9.1",
    "referencing": "0.37.0",
    "jsonschema-specifications": "2025.9.1",
    "jsonschema": "4.26.0",
    # QR codes: segno, and qrcode-artistic, its plugin for Pillow images and codes over a picture,
    # pure wheels
    "segno": "1.6.6",
    "qrcode-artistic": "3.0.2",
    # barcodes: python-barcode, its pure wheel without its docs folder and its font
    "python-barcode": "0.16.1",
    # calendars: icalendar, its pure wheel without its tests; holidays from its sdist, with its
    # carried patch
    "icalendar": "7.3.2",
    "holidays": "0.109",
    # altair's Vega-Lite charts, on jsonschema, its pure wheel; fpdf2's PDFs, under LGPL-3.0, from
    # its sdist with its carried patch
    "altair": "6.3.0",
    "fpdf2": "2.9.0",
    # python-calamine, compiled into the same library from its sdist with its carried patches
    "python-calamine": "0.10.0",
}
WHEELS = {
    "python-dateutil": "python_dateutil-2.9.0.post0-py2.py3-none-any.whl",
    "tzdata": "tzdata-2026.6-py2.py3-none-any.whl",
    "six": "six-1.17.0-py2.py3-none-any.whl",
    "pybind11": "pybind11-3.1.0-py3-none-any.whl",
    "cppy": "cppy-1.3.1-py3-none-any.whl",
    "cycler": "cycler-0.12.1-py3-none-any.whl",
    "pyparsing": "pyparsing-3.3.3-py3-none-any.whl",
    "packaging": "packaging-26.3-py3-none-any.whl",
    "fonttools": "fonttools-4.67.0-py3-none-any.whl",
    # tier A: the 27 wheels; pyyaml, markupsafe and networkx are sdists
    # (networkx's so that its carried patch has a tree to apply to)
    "openpyxl": "openpyxl-3.1.5-py2.py3-none-any.whl",
    "et-xmlfile": "et_xmlfile-2.0.0-py3-none-any.whl",
    "xlsxwriter": "xlsxwriter-3.2.9-py3-none-any.whl",
    "xlrd": "xlrd-2.0.2-py2.py3-none-any.whl",
    "pypdf": "pypdf-6.21.4-py3-none-any.whl",
    "beautifulsoup4": "beautifulsoup4-4.15.0-py3-none-any.whl",
    "soupsieve": "soupsieve-4.1.1-py3-none-any.whl",
    "html5lib": "html5lib-1.1-py2.py3-none-any.whl",
    "webencodings": "webencodings-0.6.1-py3-none-any.whl",
    "defusedxml": "defusedxml-0.7.1-py2.py3-none-any.whl",
    "xmltodict": "xmltodict-1.0.4-py3-none-any.whl",
    "tomli-w": "tomli_w-1.2.0-py3-none-any.whl",
    "jinja2": "jinja2-3.1.6-py3-none-any.whl",
    "tabulate": "tabulate-0.10.0-py3-none-any.whl",
    "charset-normalizer": "charset_normalizer-3.5.2-py3-none-any.whl",
    "patsy": "patsy-1.0.3-py2.py3-none-any.whl",
    "sympy": "sympy-1.14.0-py3-none-any.whl",
    "mpmath": "mpmath-1.3.0-py3-none-any.whl",
    "attrs": "attrs-26.1.0-py3-none-any.whl",
    "more-itertools": "more_itertools-11.2.1-py3-none-any.whl",
    "toolz": "toolz-1.2.0-py3-none-any.whl",
    "tqdm": "tqdm-4.70.1-py3-none-any.whl",
    "typing-extensions": "typing_extensions-4.16.0-py3-none-any.whl",
    "joblib": "joblib-1.6.0-py3-none-any.whl",
    "cloudpickle": "cloudpickle-3.1.2-py3-none-any.whl",
    "threadpoolctl": "threadpoolctl-3.7.0-py3-none-any.whl",
    "narwhals": "narwhals-2.27.1-py3-none-any.whl",
    "reportlab": "reportlab-5.0.1-py3-none-any.whl",  # its other parts are below
    # statsmodels' formula engine
    "formulaic": "formulaic-1.2.2-py3-none-any.whl",
    "interface-meta": "interface_meta-2.0.1-py3-none-any.whl",
    "wrapt": "wrapt-2.5.2-py3-none-any.whl",
    "pdfplumber": "pdfplumber-0.11.10-py3-none-any.whl",
    "drawsvg": "drawsvg-2.4.2-py3-none-any.whl",
    "tinycss2": "tinycss2-1.5.1-py3-none-any.whl",
    "cssselect2": "cssselect2-0.10.1-py3-none-any.whl",
    "imageio": "imageio-2.38.1-py3-none-any.whl",
    # each with more notices below
    "pytz": "pytz-2026.6-py2.py3-none-any.whl",
    "rich": "rich-15.0.0-py3-none-any.whl",
    "markdown-it-py": "markdown_it_py-4.3.0-py3-none-any.whl",
    "mdurl": "mdurl-0.1.2-py3-none-any.whl",
    "pygments": "pygments-2.21.0-py3-none-any.whl",
    "faker": "faker-40.54.0-py3-none-any.whl",
    "xyzservices": "xyzservices-2026.9.1-py3-none-any.whl",
    # pydantic and the two it imports beside typing-extensions
    "annotated-types": "annotated_types-0.8.0-py3-none-any.whl",
    "typing-inspection": "typing_inspection-0.4.5-py3-none-any.whl",
    "pydantic": "pydantic-2.14.3-py3-none-any.whl",
    # jsonschema and the two it stands on beside attrs and rpds-py
    "referencing": "referencing-0.37.0-py3-none-any.whl",
    "jsonschema-specifications": "jsonschema_specifications-2025.9.1-py3-none-any.whl",
    "jsonschema": "jsonschema-4.26.0-py3-none-any.whl",
    # QR codes
    "segno": "segno-1.6.6-py3-none-any.whl",
    "qrcode-artistic": "qrcode_artistic-3.0.2-py3-none-any.whl",
    # barcodes
    "python-barcode": "python_barcode-0.16.1-py3-none-any.whl",
    # calendars
    "icalendar": "icalendar-7.3.2-py3-none-any.whl",
    # Vega-Lite charts
    "altair": "altair-6.3.0-py3-none-any.whl",
}
# The Unicode data terms of HarfBuzz's tables and of icalendar's CLDR table, pinned as a file.
UNICODE_TERMS = "unicodetools-4fd8eca9-LICENSE"
# The licence notices of what the SDK links in, named by the line's wasi-libc and LLVM commits.
WASI_LIBC = [
    f"wasi-libc-{LINE['WASI_LIBC_COMMIT']}-{name}"
    for name in (
        "LICENSE",
        "LICENSE-APACHE",
        "LICENSE-APACHE-LLVM",
        "LICENSE-MIT",
        "musl-COPYRIGHT",
        "cloudlibc-LICENSE",
    )
]
LLVM = [
    f"llvm-{LINE['LLVM_COMMIT']}-{component}-LICENSE.TXT"
    for component in ("libcxx", "libcxxabi", "libunwind", "compiler-rt")
]
# wasi-libc's LICENSE-MIT, already pinned and shipped: a generic MIT text with no holder named, the
# text reportlab's QR encoder's notice names
MIT_TEXT = f"wasi-libc-{LINE['WASI_LIBC_COMMIT']}-LICENSE-MIT"
RESEARCH_PINS = {"python-3.14.7-wasi_sdk-24.zip"}
# matplotlib's notices beside its LICENSE/ folder: Agg's, compiled in, and the fonts' that travel
# with mpl-data (the AFM files' readme must go with them).
MPL_NOTICES = (
    "extern/agg24-svn/src/copying",
    "lib/matplotlib/mpl-data/fonts/ttf/LICENSE_DEJAVU",
    "lib/matplotlib/mpl-data/fonts/ttf/LICENSE_STIX",
    "lib/matplotlib/mpl-data/fonts/pdfcorefonts/readme.txt",
)
# contourpy's mpl2005 code came from GIST's gcntr.c (src/mpl2005_original.cpp), whose notice, the
# Regents of the University of California's, contourpy does not ship; matplotlib ships it, and it
# goes beside contourpy's own licence.
CONTOURPY_GIST_NOTICE = "LICENSE/LICENSE_YORICK"
# libxml2's own notices beside its Copyright file: the two files Copyright
# names as its exceptions, each under an ISC-style grant of its own, and timsort.h's MIT notice.
# Each is the comment at the file's head that holds these words; a file missing, or a notice not
# where it was, stops the build.
LIBXML2_NOTICES = (
    ("dict.c", ("Copyright (C) 2003-2012 Daniel Veillard.", "Permission to use, copy, modify")),
    (
        "list.c",
        ("Copyright (C) 2000 Gary Pennington and Daniel Veillard.", "Permission to use, copy"),
    ),
    ("timsort.h", ("The MIT License (MIT)", "Copyright (c) 2010-2017 Christopher Swenson.")),
)
# lxml's terms: its licence, its list of the licences in its wheels (which
# bundle GNU libiconv and zlib; this build links neither), and the BSD and ElementTree texts.
LXML_NOTICES = (
    "LICENSE.txt",
    "LICENSES.txt",
    "doc/licenses/BSD.txt",
    "doc/licenses/elementtree.txt",
)
# scipy's terms: its licence and its list of bundled licences, then the licence
# of each bundled component that is compiled in or packed, as the sdist ships it (the vendored
# subprojects and the libraries inside scipy's own tree). Tempita is a build tool and ampgo only a
# benchmark; Chebfun's Python carries its notice in place, as LICENSES_bundled.txt says.
SCIPY_NOTICES = (
    "LICENSE.txt",
    "LICENSES_bundled.txt",
    "subprojects/boost_math/math/LICENSE",
    "subprojects/xsf/LICENSE",
    "subprojects/xsf/LICENSES_bundled.txt",
    "subprojects/highs/LICENSE.txt",
    "subprojects/highs/extern/LICENCE_1_0.txt",
    "subprojects/highs/extern/filereaderlp/LICENSE",
    "subprojects/highs/extern/pdqsort/license.txt",
    "subprojects/duccfft/LICENSE.md",
    "subprojects/qhull_r/libqhull_r/COPYING.txt",
    "subprojects/unuran/license.txt",
    "subprojects/array_api_compat/array_api_compat/LICENSE",
    "subprojects/array_api_extra/LICENSE",
    "subprojects/cobyqa/LICENSE",
    "subprojects/pyprima/pyprima/LICENCE.txt",
    "scipy/_external/packaging_version/src/LICENSE.BSD",
    "scipy/_lib/_uarray/LICENSE",
    "scipy/fft/_duccfft/LICENSE.md",
    "scipy/integrate/src/LICENSE_DOP",
    "scipy/io/_fast_matrix_market/LICENSE.txt",
    "scipy/io/_fast_matrix_market/fast_matrix_market/dependencies/fast_float/LICENSE-MIT",
    "scipy/io/_fast_matrix_market/fast_matrix_market/dependencies/ryu/LICENSE-Boost",
    "scipy/ndimage/LICENSE.txt",
    "scipy/optimize/_direct/COPYING",
    "scipy/optimize/tnc/LICENSE",
    "scipy/sparse/linalg/_dsolve/SuperLU/License.txt",
    "scipy/sparse/linalg/_eigen/arpack/arnaud/LICENSE",
    "scipy/sparse/linalg/_propack/PROPACK/LICENSE",
    "scipy/spatial/COPYING_QHULL.txt",
    "scipy/stats/biasedurn/license.txt",
)
# The bundled notices scipy's LICENSES_bundled.txt points to inside source headers ("For details,
# see ..."), for the three compiled or packed here: pystreambuf (cctbx,
# BSD-3-Clause, linked in io._fast_matrix_market), Chebfun and getLebedevSphere (BSD-3-Clause and
# BSD-2-Clause, packed as bytecode). (path, words the notice must hold.)
SCIPY_HEAD_NOTICES = (
    ("scipy/io/_fast_matrix_market/src/pystreambuf.h", ("cctbx Copyright", "Redistribution")),
    ("scipy/interpolate/_bary_rational.py", ("Chebfun Developers", "Redistribution")),
    ("scipy/integrate/_lebedev.py", ("getLebedevSphere", "Redistribution")),
)
# scikit-learn's terms: its licence, then each bundled component's notice,
# labelled with its path in the sdist. Comments do not survive compilation to .pyc, so these parts
# are where the zip's users meet the notices of the vendored Python. A file's licence file is taken
# whole; a notice inside a source file is its exact lines, which must hold the words given, so an
# upstream change that moves it stops the build. (path, first line, last line, words.)
SKLEARN_TOP = "scikit_learn-1.9.1"
SKLEARN_FILES = (
    "COPYING",
    "sklearn/svm/src/liblinear/COPYRIGHT",
    "sklearn/externals/array_api_compat/LICENSE",
    "sklearn/externals/array_api_extra/LICENSE",
)
SKLEARN_LINES = (
    # libsvm's BSD-3-Clause-style notice, the comment that opens svm.cpp
    (
        "sklearn/svm/src/libsvm/svm.cpp",
        1,
        32,
        ("Chih-Chung Chang and Chih-Jen Lin", "Redistribution"),
    ),
    # liac-arff (MIT)
    (
        "sklearn/externals/_arff.py",
        1,
        25,
        ("Renato de Pontes Pereira", "Permission is hereby granted"),
    ),
    # packaging's two modules (BSD-2-Clause)
    ("sklearn/externals/_packaging/version.py", 4, 26, ("Donald Stufft", "Redistribution")),
    ("sklearn/externals/_packaging/_structures.py", 4, 26, ("Donald Stufft", "Redistribution")),
    # MurmurHash3's public-domain statement
    ("sklearn/utils/src/MurmurHash3.cpp", 2, 3, ("Austin Appleby", "placed in the public")),
    # CPython's pprint, adapted: the PSF licence in full and the summary of changes it asks for
    ("sklearn/utils/_pprint.py", 7, 67, ("Python Software Foundation", "summary of changes")),
    # the pytest-derived lines of a module that ships (it is not under tests/)
    ("sklearn/utils/_testing.py", 575, 577, ("derived from pytest", "MIT License")),
    # HDBSCAN's code, from Leland McInnes' hdbscan (BSD-3-Clause): the five files of
    # cluster/_hdbscan/ carry its terms, and _tree.pxd its notice whole (the build's notice sweep)
    ("sklearn/cluster/_hdbscan/_tree.pxd", 1, 28, ("Leland McInnes", "Redistribution")),
    # StratifiedGroupKFold's fold assignment, based on a Kaggle kernel under Apache-2.0, with the
    # list of changes Apache-2.0 4(b) asks for (the build's notice sweep); the licence text follows
    ("sklearn/model_selection/_split.py", 1001, 1015, ("kaggle", "Apache 2.0 License")),
)
# Three adaptations whose files carry no full notice: the projects' own licence texts, pinned.
SKLEARN_PINNED = (
    ("numpydoc-894c8c47-LICENSE.txt", "numpydoc, for sklearn/externals/_numpydoc/docscrape.py"),
    ("django-1dae4ac1-LICENSE", "django, for the slugify adaptation in sklearn/datasets/_base.py"),
    # the MIT permission text for _testing.py's pytest-derived lines
    ("pytest-0d90a31d-LICENSE", "pytest, for the derived lines of sklearn/utils/_testing.py"),
)
# The six bundled datasets: three are copies of sets UCI publishes under CC BY 4.0, which asks for
# this attribution.
SKLEARN_DATA = """\
scikit-learn 1.9.1 bundles six datasets (sklearn/datasets/data/), each with a description
(sklearn/datasets/descr/), which a loader's DESCR returns and which carries the full citation.
This release packs them unchanged from scikit-learn 1.9.1's copy.

Three are copies of datasets the UCI Machine Learning Repository publishes under the Creative
Commons Attribution 4.0 International licence (CC BY 4.0,
https://creativecommons.org/licenses/by/4.0/):

- Optical Recognition of Handwritten Digits (load_digits, its test set). Creator: E. Alpaydin, as
  descr/digits.rst cites. Source: https://archive.ics.uci.edu/dataset/80. Licence: CC BY 4.0.
  Unchanged from scikit-learn 1.9.1's copy.
- Breast Cancer Wisconsin (Diagnostic) (load_breast_cancer). Creators: W. H. Wolberg, W. N.
  Street, O. L. Mangasarian, as descr/breast_cancer.rst cites. Source:
  https://archive.ics.uci.edu/dataset/17. Licence: CC BY 4.0. Unchanged from scikit-learn 1.9.1's
  copy.
- Wine (load_wine). Original owners: M. Forina et al., PARVUS, as descr/wine_data.rst cites.
  Source: https://archive.ics.uci.edu/dataset/109. Licence: CC BY 4.0. Unchanged from scikit-learn
  1.9.1's copy.

Iris (load_iris) is taken from R. A. Fisher, "The use of multiple measurements in taxonomic
problems", Annual Eugenics 7, Part II, 179-188 (1936), as descr/iris.rst says; UCI's copy
(https://archive.ics.uci.edu/dataset/53, CC BY 4.0) differs from it in two points.

Diabetes (load_diabetes; B. Efron, T. Hastie, I. Johnstone and R. Tibshirani, 2004) and Linnerud
(load_linnerud; M. Tenenhaus, 1998) state no terms.

The two sample photographs of sklearn/datasets/images/ (CC BY 2.0) are not in this release.
"""
# statsmodels' terms, as scikit-learn's: its licence, COPYRIGHTS.txt (the
# numpy, scipy, pandas, matplotlib, scikit-learn and qsturng-py code it carries), the licences of
# its two folders that have their own, each bundled component the build's notice sweep found, the
# pinned licence texts of the two projects whose adapted code carries none, and its datasets'
# terms, read from each dataset module's own COPYRIGHT. (path, first line, last line, words.)
STATSMODELS_TOP = "statsmodels-0.15.0"
STATSMODELS_FILES = (
    "LICENSE.txt",
    "COPYRIGHTS.txt",
    "statsmodels/multivariate/factor_rotation/LICENSE.txt",
    "statsmodels/multivariate/factor_rotation/COPYRIGHTS.txt",
    "statsmodels/stats/libqsturng/LICENSE.txt",
)
STATSMODELS_LINES = (
    # parallel_func, copied from mne-python (its licence text pinned below)
    ("statsmodels/tools/parallel.py", 1, 12, ("mne-python", "Simplified BSD")),
    # the docstring parser, copied from numpydoc (its licence text pinned below)
    ("statsmodels/tools/docstring.py", 1, 1, ("NumpyDoc",)),
    # Peter John Acklam's inverse normal, from a Perl port, inside libqsturng
    ("statsmodels/stats/libqsturng/qsturng_.py", 1926, 1961, ("dfield", "Peter John Acklam")),
    # the STL port of the NETLIB Fortran (compiled in)
    ("statsmodels/tsa/stl/_stl.pyx", 3, 13, ("Kevin Sheppard", "NETLIB")),
    # the boxplot variations' origin
    ("statsmodels/graphics/boxplots.py", 3, 4, ("Flavio Coelho", "Teemu Ikonen")),
    # quantile regression's IRLS, translated from Matlab with its author's permission
    ("statsmodels/regression/quantile_regression.py", 1, 16, ("Mohammadi", "with permission")),
)
STATSMODELS_PINNED = (
    ("mne-python-2c4a3b03-LICENSE.txt", "mne-python, for statsmodels/tools/parallel.py"),
    ("numpydoc-894c8c47-LICENSE.txt", "numpydoc, for statsmodels/tools/docstring.py"),
)
# The datasets that ship (each module's COPYRIGHT says public domain) and those whose files stay
# out, each named with its module's own statement.
STATSMODELS_DATASETS = (
    "anes96", "co2", "danish_data", "elec_equip", "elnino", "engel", "grunfeld", "longley",
    "macrodata", "modechoice", "nile", "randhie", "stackloss", "statecrime", "strikes", "sunspots",
)  # fmt: skip
STATSMODELS_LEFT_OUT = (
    "cancer", "ccard", "china_smoking", "committee", "copper", "cpunish", "fair", "fertility",
    "heart", "interest_inflation", "scotland", "spector", "star98",
)  # fmt: skip
# OpenBLAS's terms: its own licence and Reference-LAPACK's, whose C translation it carries.
OPENBLAS_NOTICES = ("LICENSE", "lapack-netlib/LICENSE")
# What each carried patch changes, for the notice of a modified file that Apache-2.0 §4(b) asks of
# regex's and that python-calamine's notice gives too: keyed by the patch's path, which the notice
# names, so a patch added or deleted without its line here stops the build.
MODIFIED = {
    "recipes/patches/regex-2026.9.29/0001-callback-signatures.patch": (
        "five callbacks gain the parameter CPython passes"
    ),
    "recipes/patches/regex-2026.9.29/0002-timeout-ticks.patch": (
        "clock ticks kept in 64 bits, so timeout= fires past 2.147 s"
    ),
    # rpds-py is MIT; its notice names its patches the same way, so a reader sees what changed
    "recipes/patches/rpds_py-2026.9.1/0001-the-library-is-also-an-rlib.patch": (
        "the library is declared an rlib as well as a cdylib, and no code changes"
    ),
    "recipes/patches/rpds_py-2026.9.1/0002-pyo3-0-30.patch": (
        "PyO3 0.30 is asked for in place of 0.29, and no code changes"
    ),
    "recipes/patches/holidays-0.109/0001-read-translations-through-the-package-loader.patch": (
        "the translations' catalogues read through the package's loader when its locale folder"
        " is not on disk"
    ),
    "recipes/patches/python_calamine-0.10.0/0001-the-library-is-also-an-rlib.patch": (
        "the library is declared an rlib as well as a cdylib, and no code changes"
    ),
    "recipes/patches/python_calamine-0.10.0/0002-calamine-0-39-for-rustsec-2026-0628.patch": (
        "calamine 0.39.0 is asked for in place of 0.38.0, for its fixes to malformed files, and "
        "no code changes"
    ),
}
# tqdm is MPL-2.0 AND MIT, and the zip ships it as bytecode, MPL-2.0's Executable Form:
# the release carries its source, the pinned wheel unchanged (its SHA-256 is the
# pin's), and its notice holds the full MPL-2.0 text, which the wheel's LICENCE only names.
TQDM_WHEEL = "tqdm-4.70.1-py3-none-any.whl"
TQDM_SOURCE = "tqdm-4.70.1-source.whl"
TQDM_URL = (
    "https://files.pythonhosted.org/packages/a7/03/"
    "921a3d3c75785aca9ebfbfcabfbc3a1be12e2ab5265deb026d55a5a3f83e/" + TQDM_WHEEL
)
TQDM_TAG = "https://github.com/tqdm/tqdm/tree/v4.70.1"
MPL_TEXT = "spdx-31ba1a50-MPL-2.0.txt"
# sympy's LaTeX grammar and its generated parser carry their own MIT notice inside the package,
# where wheel_licences does not look.
SYMPY_WHEEL = "sympy-1.14.0-py3-none-any.whl"
SYMPY_NESTED = "sympy/parsing/latex/LICENSE.txt"
# seaborn's notice: its licence, then the licences of the five pieces of code
# it vendors in seaborn/external/ (appdirs, husl, numpydoc, packaging, scipy), from its sdist.
SEABORN_NOTICES = (
    "LICENSE.md",
    "licences/APPDIRS_LICENSE",
    "licences/HUSL_LICENSE",
    "licences/NUMPYDOC_LICENSE",
    "licences/PACKAGING_LICENSE",
    "licences/SCIPY_LICENSE",
)
# pdfminer.six's notices beside its MIT licence, comments in its code that compilation drops: each
# (file, first line, last line, words the lines must hold). _saslprep.py is MongoDB's, under
# Apache-2.0 (whose text follows), with Matthias Valvekens' changes under pyHanko's MIT licence;
# glyphlist.py holds Adobe's Glyph List under its notice, fontmetrics.py the Adobe Core 35 AFM
# files' terms; arcfour.py and runlength.py are in the public domain.
PDFMINER_TOP = "pdfminer_six-20260107"
PDFMINER_NOTICES = (
    ("pdfminer/_saslprep.py", 1, 16, ("MongoDB", "Apache License, Version 2.0", "pyHanko")),
    ("pdfminer/glyphlist.py", 16, 46, ("Adobe Systems Incorporated", "Permission is hereby")),
    ("pdfminer/fontmetrics.py", 12, 27, ("Adobe Core 35 AFM", "paragraph is not modified")),
    ("pdfminer/arcfour.py", 1, 3, ("public domain",)),
    ("pdfminer/runlength.py", 1, 5, ("public domain",)),
)
# xarray's notice: its Apache-2.0 licence, then every file of its sdist's licenses folder, the
# notices of the code it adapts (from dask, pandas, NumPy, seaborn, scikit-learn, anytree and
# Python) and of its HTML view's icons (IcoMoon's, CC BY 4.0).
XARRAY_TOP = "xarray-2026.9.0"
# The notices of the pure packages packed from wheels beyond each wheel's licence files: lines
# of the wheel's own members (member, first and last line counted from 1, words the lines must
# hold), read once the wheel matches its pin, then the pinned texts those lines name.
PURE_NOTICES = {
    "rich": (
        ("rich/_spinners.py", 2, 19, ("cli-spinners", "Sindre Sorhus", "Permission is hereby")),
        ("rich/_unicode_data/unicode17-0-0.py", 1, 2, ("Data from wcwidth project",)),
        ("rich/filesize.py", 1, 1, ("Borrowed from", "pyfilesystem2")),
        ("rich/progress.py", 808, 808, ("Based on", "tqdm")),
        ("rich/syntax.py", 62, 63, ("based on", "pygments")),
    ),
    "markdown-it-py": (
        ("markdown_it/_punycode.py", 1, 21, ("Mathias Bynens", "Permission is hereby granted")),
    ),
    "pygments": (
        ("pygments/lexers/robotframework.py", 11, 23, ("Nokia Siemens Networks", "Apache")),
        ("pygments/styles/solarized.py", 5, 8, ("Solarized", "licensed under MIT")),
        ("pygments/formatters/terminal256.py", 7, 9, ("xterm256-conv", "Wolfgang Frisch")),
        ("pygments/lexers/configs.py", 1130, 1130, ("adapted from CPython's tomllib",)),
    ),
    "faker": (
        ("faker/providers/geo/__init__.py", 13, 13, ("geonames.org", "Attribution 3.0")),
        ("faker/providers/address/it_IT/__init__.py", 11, 11, ("geonames.org",)),
        ("faker/providers/address/mk_MK/__init__.py", 84, 84, ("OpenStreetMap",)),
        ("faker/providers/color/color.py", 6, 8, ("randomColor", "CC0", "randomcolor-py")),
        ("faker/providers/person/hu_HU/__init__.py", 6, 18, ("public domain",)),
        ("faker/providers/date_time/th_TH/__init__.py", 8, 12, ("Public Domain or CC0",)),
    ),
    "xyzservices": (
        ("xyzservices-2026.9.1.dist-info/METADATA", 102, 108, ("leaflet-providers", "BSD")),
    ),
    "icalendar": (
        ("icalendar/timezone/windows_to_olson.py", 1, 20, ("Unicode Consortium", "c33a1f0a")),
        ("icalendar/timezone/zoneinfo.py", 131, 147, ("copied from rrule.replace", "/64915638/")),
    ),
    "altair": (
        ("altair/utils/server.py", 1, 5, ("adapted from the mpld3 package",)),
        ("altair/utils/mimebundle.py", 332, 337, ("Taken from IPython.display",)),
        ("altair/utils/html.py", 172, 174, ("ported over from altair_saver",)),
        ("altair/utils/_dfi_types.py", 1, 4, ("Copied from", "data-apis.org/dataframe-protocol")),
    ),
}
# rich takes tables from wcwidth and code from PyFilesystem2, each MIT, whose licences its wheel
# does not carry: each is read from that project's pinned wheel, which is not packed.
RICH_TAKEN = {
    "wcwidth": "wcwidth-0.9.4-py3-none-any.whl",
    "PyFilesystem2": "fs-2.4.16-py2.py3-none-any.whl",
}
ICALENDAR_DATEUTIL = """icalendar/timezone/zoneinfo.py, lines 131-147, pickle_rrule_with_cache, is,
as its docstring says, mainly copied from python-dateutil's rrule.replace. python-dateutil
2.9.0.post0 ships in this release; its terms are in LICENSES/python-dateutil.txt.
"""
TEXT_UNIDECODE = "text-unidecode-1.3.tar.gz"
TEXT_UNIDECODE_LICENSE = "text-unidecode-1.3/LICENSE"
BSD_2_TEXT = "spdx-31ba1a50-BSD-2-Clause.txt"
FAKER_DATA = """Faker's third-party data, with the terms its files state:
- faker/decode/codes.py, the table faker/decode/__init__.py transliterates with, equals
  text-unidecode 1.3's, which is offered under the Artistic License or the GPL; it is used here
  under the Artistic License, the text of which text-unidecode's LICENSE, below, holds.
- faker/providers/geo/ and faker/providers/address/it_IT/: data from GeoNames (geonames.org),
  under the Creative Commons Attribution 3.0 License
  (https://creativecommons.org/licenses/by/3.0/).
- faker/providers/address/mk_MK/: street names from OpenStreetMap. Contains information from
  OpenStreetMap (© OpenStreetMap contributors), which is made available under the Open Database
  License (https://opendatacommons.org/licenses/odbl/).
- faker/providers/color/color.py: adapted from randomColor (CC0) and randomcolor-py (MIT, whose
  text follows).
- faker/providers/person/hu_HU/: the Government of Hungary's records, in the public domain.
- faker/providers/date_time/th_TH/: thai_strftime, adapted from code in the public domain or
  under CC0 1.0.
"""
# folium's notice: its licence, and the line of the plugin adapted from Leaflet.encoded.
FOLIUM_TOP = "folium-0.20.0"
# fpdf2's lines beyond its licence: its RC4 code's sources and its colour profile's terms.
FPDF2_TOP = "fpdf2-2.9.0"
FPDF2_NOTICES = (
    ("fpdf/encryption.py", 49, 55, ("ARC4", "manojpandey/rc4 (MIT License)")),
    ("fpdf/data/color_profiles/sRGB2014.icc.LICENSE", 1, 9, ("International Color",)),
)
FOLIUM_NOTICES = (("folium/plugins/encoded.py", 67, 67, ("Adapted from", "Leaflet.encoded")),)
# holidays from its sdist's tree: its licence, the contributors it names, and the Thai lunisolar
# calendar's line naming the PHP code it is based on, which states no terms.
HOLIDAYS_TOP = "holidays-0.109"
HOLIDAYS_NOTICES = (("holidays/calendars/thai.py", 95, 97, ("based on", "Ninenik Narkdee")),)
BRANCA_TOP = "branca-0.8.2"
BRANCA_DATA = """branca's colour schemes (branca/_schemes.json, read by branca/utilities.py's
color_brewer and branca/colormap.py) are ColorBrewer's, by Cynthia Brewer, Mark Harrower and The
Pennsylvania State University, under the Apache License 2.0, whose text follows; viridis among
them is matplotlib's, by Nathaniel J. Smith, Stefan van der Walt and Eric Firing, under CC0 1.0.
"""
# plotly's notice: its MIT licence; the notices in its colour modules' docstrings (CARTOColors
# under CC BY 3.0 US, cmocean under MIT, whose text is pinned, colorbrewer under the Apache licence,
# whose text follows) and vendored pypng's (MIT); plotly.js's head comment and the bundled
# libraries' notices its build keeps (each a /*! comment), with maplibre-gl-js's licence, which
# plotly.js names only by URL, pinned; and the sources its datasets' loaders state.
PLOTLY_TOP = "plotly-7.1.0"
PLOTLY_NOTICES = (
    ("_plotly_utils/colors/carto.py", 1, 7, ("CARTOColors", "creativecommons.org/licenses/by/3.0")),
    ("_plotly_utils/colors/cmocean.py", 1, 7, ("cmocean", "MIT license")),
    ("_plotly_utils/colors/colorbrewer.py", 1, 7, ("colorbrewer", "Apache license")),
    ("_plotly_utils/png.py", 3, 32, ("pypng", "LICENCE (MIT)", "Permission is hereby granted")),
)
PLOTLY_JS = "plotly/package_data/plotly.min.js"
PLOTLY_PINNED = (
    (
        "cmocean-501d10ef-LICENSE.txt",
        "cmocean's licence, which _plotly_utils/colors/cmocean.py names",
    ),
    ("maplibre-gl-js-v6.9.0-LICENSE.txt", "maplibre-gl-js's licence, which plotly.min.js names"),
)
PLOTLY_DATA = """plotly's datasets (plotly/package_data/datasets), each with the source its loader in
plotly/data/__init__.py states; the others state none:
- gapminder: https://www.gapminder.org/data/
- tips: https://vincentarelbundock.github.io/Rdatasets/doc/reshape2/tips.html
- iris: https://en.wikipedia.org/wiki/Iris_flower_data_set
- wind, election and election.geojson, carshare, stocks, experiment, medals: no source stated
"""  # noqa: E501
# reportlab's third-party notices, comments in its code that
# compilation drops: each file's leading comment block, byte for byte from the pinned wheel, after
# its wheel's LICENSE. (file, words the block must hold, what the heading says.) Sarna's notice
# heads seven files of reportlab/graphics/barcode/, named in the heading, outside the compared
# bytes; the QR encoder's names the MIT licence, whose text follows it.
REPORTLAB_WHEEL = "reportlab-5.0.1-py3-none-any.whl"
SARNA_FILES = ("__init__", "code128", "code39", "code93", "common", "fourstate", "usps")
REPORTLAB_NOTICES = (
    (
        "reportlab/graphics/barcode/__init__.py",
        ("Tyler C. Sarna", "This product includes software developed by Tyler C. Sarna."),
        "Tyler C. Sarna's BSD-4-Clause notice, which heads "
        + ", ".join(f"{n}.py" for n in SARNA_FILES[:-1])
        + f" and {SARNA_FILES[-1]}.py in reportlab/graphics/barcode/",
    ),
    (
        "reportlab/pdfbase/_glyphlist.py",
        ("Copyright 2002-2019 Adobe", "Redistribution and use"),
        "Adobe's BSD-3-Clause notice for the Adobe Glyph List",
    ),
    (
        "reportlab/graphics/barcode/qrencoder.py",
        ("Open End AB", "Kazuhiko Arase", "Licensed under the MIT license"),
        "Open End AB's and Kazuhiko Arase's notice; the MIT licence it names follows",
    ),
)
# cairo is used under the Mozilla Public License 1.1, one of the two licences its COPYING offers
# for every file of the library; MPL-1.1 section 3.6 asks the executable's notice to say where the
# source is. Its sweep found eight compiled files under more liberal, MIT-style terms of their own,
# each of whose leading notices ships too (a ninth, cairo-font-face-twin-data.c, points to
# cairo-font-face-twin.c, which is MPL-1.1 or LGPL-2.1).
CAIRO_TOP = "cairo-1.18.6"
CAIRO_TARBALL = "cairo-1.18.6.tar.xz"
CAIRO_URL = "https://www.cairographics.org/releases/cairo-1.18.6.tar.xz"
CAIRO_MIT_FILES = (
    "src/cairo-clip-tor-scan-converter.c",
    "src/cairo-freelist.c",
    "src/cairo-mono-scan-converter.c",
    "src/cairo-pattern.c",
    "src/cairo-spans.c",
    "src/cairo-time.c",
    "src/cairo-tor-scan-converter.c",
    "src/cairo-tor22-scan-converter.c",
)
# pixman: its COPYING, then the X11-style notice that heads each compiled file the sweep found
# with one of its own.
PIXMAN_TOP = "pixman-0.46.4"
PIXMAN_NOTICE_FILES = tuple(
    f"pixman/{n}.c"
    for n in (
        "pixman-access", "pixman-arm", "pixman-bits-image", "pixman-combine32",
        "pixman-conical-gradient", "pixman-edge", "pixman-fast-path", "pixman-general",
        "pixman-gradient-walker", "pixman-image", "pixman-implementation",
        "pixman-linear-gradient", "pixman-matrix", "pixman-mips", "pixman-ppc",
        "pixman-radial-gradient", "pixman-region16", "pixman-region32", "pixman-region64f",
        "pixman-riscv", "pixman-solid-fill", "pixman-timer", "pixman-trap", "pixman-utils",
        "pixman-x86", "pixman",
    )
)  # fmt: skip
# CairoSVG is LGPL-3.0-or-later, whose text builds on GPL-3.0's, pinned from SPDX's list.
CAIROSVG_TOP = "cairosvg-2.9.1"
# cffi's closure allocator is CPython's, which its LICENSE's "except when otherwise stated" covers.
CFFI_CLOSURE_NOTICE = """\
src/c/malloc_closure.h, compiled into cffi's C backend, is from CPython's Modules/_ctypes
(malloc_closure.c), with edits, as its head comment says. It is under the Python Software
Foundation License, whose text is in LICENSES/cpython.txt.
"""
# Pygments' TOML lexer adapts CPython's tomllib, which the PSF licence covers.
PYGMENTS_TOMLLIB_NOTICE = """\
pygments/lexers/configs.py's TOML patterns are adapted from CPython's tomllib, as the line above
says. tomllib is under the Python Software Foundation License, whose text is in
LICENSES/cpython.txt.
"""
GPL_TEXT = "spdx-31ba1a50-GPL-3.0-only.txt"
CAIROSVG_FACTS = """\
CairoSVG 2.9.1 is in this release as Python source and as bytecode compiled from it: both are in
python-stdlib.zip under cairosvg/, the source beside each .pyc. The source is the pinned sdist,
https://files.pythonhosted.org/packages/c6/80/db62c0a96d2e55282c83524f6b1d02f09c7fd7f612e93bf83e30de1dc75c/cairosvg-2.9.1.tar.gz,
with one recorded change, made 2026-10-31, recipes/patches/cairosvg-2.9.1/0001-read-version-through-the-package-loader.patch,
which reads its VERSION file through the package's loader, and without its test module; the
release's recipe rebuilds the zip from them.

CairoSVG is imported by name (drawsvg imports it when it rasterizes), never linked: the guest
links cairo, which cairocffi binds, and CairoSVG calls cairocffi. A program can use a modified
CairoSVG of its own: it grants a folder holding it (import_path), and moves that folder ahead of
the zip on sys.path before CairoSVG's first import. A starting image made with
make_package_snapshot() imports CairoSVG while it is made; such an image leaves CairoSVG out with
packages=, or its code moves the path first.

These facts concern GPL-3.0 section 6(d) and LGPL-3.0 section 4(d)(1); this notice makes no claim
that they are met.
"""  # noqa: E501


FPDF2_FACTS = """\
fpdf2 2.9.0 is in this release as Python source and as bytecode compiled from it: both are in
python-stdlib.zip under fpdf/, the source beside each .pyc. The source is the pinned sdist,
https://files.pythonhosted.org/packages/ec/be/440da8ede1cf7aaff73be5c5a6d0dc6f2938df6604ffbc313f9c6dc63f55/fpdf2-2.9.0.tar.gz,
with one recorded change, made 2026-12-04, recipes/patches/fpdf2-2.9.0/0001-import-the-https-handler-only-where-python-has-ssl.patch,
which defines fpdf/image_parsing.py's HTTPS handler only where Python has ssl, so fpdf2 imports
without it; the release's recipe rebuilds the zip from them.

fpdf2 is imported by name, never linked into python.wasm, and the default snapshot imports none
of it. A program can use a modified fpdf2 of its own: it grants a folder holding it (import_path),
and moves that folder ahead of the zip on sys.path before fpdf's first import. A starting image
made with make_package_snapshot() imports fpdf2 while it is made; such an image leaves fpdf2 out
with packages=, or its code moves the path first.

These facts concern GPL-3.0 sections 4 and 6(d) and LGPL-3.0 section 4(d)(1); this notice makes no
claim that they are met.
"""  # noqa: E501


# The snapshot's pre-import list has one source, the recipe's #define.
# The start step frozen into the binaries, and the words it names for what it takes from the host.
HOST_FEATURES_RECIPE = "recipes/reactor_bootstrap.py"
HOST_FEATURE_WORD = re.compile(r"[a-z][a-z0-9-]*")
PREIMPORT_RECIPE = "recipes/reactor_main.c"
PREIMPORT_DEFINE = re.compile(r'^#define PREIMPORT((?: \\\n    "[^"\\]*")+)$', re.M)
LICENCE_NAME = re.compile(r"(LICEN[CS]E|COPYING|NOTICE)[^/]*$", re.I)
# What a program imports to use each distribution: a starting image of every package imports it.
SNAPSHOT_PACKAGES_RECIPE = "recipes/snapshot-packages.txt"
DOTTED_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")


def host_features(text: str) -> str:
    """What the frozen start step takes from the host, as MANIFEST's x-host-features line names
    it, read from the recipe's one `HOST_FEATURES = (...)` tuple of words without running the
    file; none, more than one, or anything but plain words stops the build."""
    found = [
        node.value
        for node in ast.parse(text).body
        if isinstance(node, ast.Assign)
        and [getattr(t, "id", None) for t in node.targets] == ["HOST_FEATURES"]
    ]
    if len(found) != 1:
        raise SystemExit(f"{HOST_FEATURES_RECIPE}: {len(found)} HOST_FEATURES tuples, not one")
    words = found[0]
    if not isinstance(words, ast.Tuple) or not words.elts:
        raise SystemExit(f"{HOST_FEATURES_RECIPE}: HOST_FEATURES is not a tuple of words")
    out = []
    for elt in words.elts:
        if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
            raise SystemExit(f"{HOST_FEATURES_RECIPE}: HOST_FEATURES holds a non-word")
        if not HOST_FEATURE_WORD.fullmatch(elt.value):
            raise SystemExit(f"{HOST_FEATURES_RECIPE}: {elt.value!r} is not a feature word")
        out.append(elt.value)
    return " ".join(out)


def preimport_list(text: str) -> str:
    """The modules the snapshot pre-imports, as MANIFEST's x-preimport line names them, read from
    the recipe's one `#define PREIMPORT`, whose strings together are one import statement; none,
    or more than one, stops the build."""
    found = PREIMPORT_DEFINE.findall(text)
    if len(found) != 1:
        raise SystemExit(f"{PREIMPORT_RECIPE}: {len(found)} '#define PREIMPORT' lines, not one")
    names = re.fullmatch(r"import (.+)", "".join(re.findall('"(.*)"', found[0])))
    if names is None:
        raise SystemExit(f"{PREIMPORT_RECIPE}: PREIMPORT is not one import statement")
    return names[1]


def snapshot_packages(text: str, packages: dict[str, str]) -> list[tuple[str, list[str]]]:
    """Each distribution of `packages` with the names a program imports to use it, in the recipe
    file's order, a name already on an earlier line dropped. A distribution with no line, a line
    for no distribution, a second line, a line without its colon and a name that is not a dotted
    Python name each stop the build, named."""
    pairs: list[tuple[str, list[str]]] = []
    seen: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        dist, colon, rest = line.partition(":")
        dist = dist.strip()
        if not colon:
            raise SystemExit(f"{SNAPSHOT_PACKAGES_RECIPE}: {line!r} has no colon")
        if dist not in packages:
            raise SystemExit(f"{SNAPSHOT_PACKAGES_RECIPE}: {dist} has no package line")
        if any(d == dist for d, _ in pairs):
            raise SystemExit(f"{SNAPSHOT_PACKAGES_RECIPE}: {dist} has a second line")
        names = []
        for name in rest.split():
            if not DOTTED_NAME.fullmatch(name):
                raise SystemExit(
                    f"{SNAPSHOT_PACKAGES_RECIPE}: {dist}: {name!r} is not a dotted Python name"
                )
            if name not in seen:
                seen.add(name)
                names.append(name)
        pairs.append((dist, names))
    missing = [d for d in packages if all(d != listed for listed, _ in pairs)]
    if missing:
        raise SystemExit(f"{SNAPSHOT_PACKAGES_RECIPE}: no line for {', '.join(missing)}")
    return pairs


def snapshot_package_lines(pairs: list[tuple[str, list[str]]]) -> list[str]:
    """MANIFEST's x-snapshot-package lines: one per distribution with names, in order."""
    return [f"x-snapshot-package {dist} {' '.join(names)}" for dist, names in pairs if names]


def _remove(path: Path) -> None:
    """Remove a folder, retrying as scripts/steps/remove.sh does: Finder can write into it while
    it is emptied. A path already gone is success."""
    for _ in range(3):
        if os.path.islink(path) or os.path.isfile(path):
            try:
                os.unlink(path)
            except OSError:
                pass
        else:
            shutil.rmtree(path, ignore_errors=True)  # goes on past an entry, as rm -rf does
        if not os.path.lexists(path):
            return
    raise SystemExit(f"ERROR: cannot remove {path}")


def drop_litter(folder: Path) -> None:
    """Delete litter from a folder this script made, before it is listed: a litter file, and a
    litter folder whole."""
    for p in sorted(folder.rglob("*"), reverse=True):  # a folder's entries before the folder
        if not is_litter(p.name) or not os.path.lexists(p):
            continue
        if p.is_dir() and not p.is_symlink():
            _remove(p)
        else:
            p.unlink()


def listed_files(folder: Path) -> list[Path]:
    """The set's files for SHA256SUMS. Litter written after drop_litter is never listed (any path
    with a litter part), and the judge forgives exactly those names."""
    return sorted(
        p
        for p in folder.rglob("*")
        if p.is_file() and not has_litter(p.relative_to(folder).as_posix())
    )


def licence_files(folder: Path) -> list[Path]:
    """A licence folder's files, without litter: each is packed into a LICENSES file."""
    return sorted(p for p in folder.iterdir() if not is_litter(p.name))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def notice(parts: list[tuple[str, bytes]]) -> bytes:
    """The parts joined unaltered, each after a one-line header naming it."""
    out = b""
    for label, data in parts:
        out += f"==== {label} ====\n".encode() + data
        if not data.endswith(b"\n"):
            out += b"\n"
        out += b"\n"
    return out


def wheel_licences(wheel: Path) -> list[tuple[str, bytes]]:
    """A pinned wheel's licence files, read from its bytes once they match its pin."""
    with zipfile.ZipFile(io.BytesIO(pinned_bytes(wheel.parent, wheel.name))) as z:
        names = sorted(
            n
            for n in z.namelist()
            if ".dist-info/" in n and not n.endswith("/") and LICENCE_NAME.search(n)
        )
        return [(f"{wheel.name}: {n}", z.read(n)) for n in names]


def pinned_bytes(d: Path, name: str) -> bytes:
    """A pinned download's bytes, checked against its line in downloads/SHA256SUMS first."""
    rows = (d / "SHA256SUMS").read_text().splitlines()
    want = [row.split()[0] for row in rows if row.split()[1:] == [name]]
    data = (d / name).read_bytes()
    if len(want) != 1 or hashlib.sha256(data).hexdigest() != want[0]:
        raise SystemExit(f"downloads/{name} does not match its pin")
    return data


def tqdm_source_part(source: bytes) -> bytes:
    """Where tqdm's source is: first the copy this release carries, then, for convenience, PyPI
    and the project's tag."""
    return (
        "tqdm is MPL-2.0 AND MIT. This release ships it as bytecode in python-stdlib.zip,\n"
        "MPL-2.0's Executable Form. Its Source Code Form travels with the release, unchanged:\n"
        f"  LICENSES/{TQDM_SOURCE}, the pinned wheel {TQDM_WHEEL}, which holds tqdm's .py files,\n"
        f"  SHA-256 {hashlib.sha256(source).hexdigest()} (MANIFEST's pin line for {TQDM_WHEEL}).\n"
        "The same file is on PyPI, and the source is in the project's repository at its tag:\n"
        f"  {TQDM_URL}\n"
        f"  {TQDM_TAG}\n"
    ).encode()


def hacl_notice(cp: Path) -> bytes:
    """The MIT notice at the head of HACL*'s sources, as CPython ships them."""
    text = (cp / "Modules" / "_hacl" / "Hacl_Hash_SHA2.h").read_text()
    end = text.index("*/")
    if "MIT License" not in text[:end] or "Permission is hereby granted" not in text[:end]:
        raise SystemExit("HACL*'s header no longer carries its MIT notice")
    return (text[: end + 2] + "\n").encode()


def sqlite_notice(b: Path) -> bytes:
    """SQLite has no licence file: it is public domain, and its blessing heads each source file."""
    text = (b / "sqlite-autoconf-3540100" / "sqlite3.h").read_text()
    end = text.index("*/")
    if "disclaims copyright" not in text[:end] or "May you do good" not in text[:end]:
        raise SystemExit("sqlite3.h no longer opens with SQLite's blessing")
    return (text[: end + 2] + "\n").encode()


# The words divsufsort.c's notice must hold: its author, and MIT's grant and warranty lines.
ZSTD_MIT = (
    "Yuta Mori",
    "Permission is hereby granted, free of charge",
    'THE SOFTWARE IS PROVIDED "AS IS"',
)


def head_notice(path: Path, words: tuple[str, ...]) -> bytes:
    """The first of a C file's two leading comments that holds every one of `words`."""
    if not path.is_file():
        raise SystemExit(f"{path.name} is missing: its licence notice cannot be read")
    text = path.read_text()
    start = 0
    for _ in range(2):
        begin = text.find("/*", start)
        end = text.find("*/", begin)
        if begin < 0 or end < 0:
            break
        comment = text[begin : end + 2]
        if all(w in comment for w in words):
            return (comment + "\n").encode()
        start = end + 2
    raise SystemExit(f"{path.name} no longer opens with the notice {words[0]!r}")


def hash_notice(path: Path, words: tuple[str, ...]) -> bytes:
    """A Python file's leading `#` comment, which must hold every one of `words`."""
    if not path.is_file():
        raise SystemExit(f"{path.name} is missing: its licence notice cannot be read")
    lines = []
    for text in path.read_text().splitlines():
        if not text.startswith("#"):
            break
        lines.append(text)
    comment = "\n".join(lines) + "\n"
    if not all(w in comment for w in words):
        raise SystemExit(f"{path.name} no longer opens with the notice {words[0]!r}")
    return comment.encode()


def leading_comment(data: bytes, name: str, words: tuple[str, ...]) -> bytes:
    """A Python file's leading comment block, byte for byte: its first lines that begin with `#`,
    up to the first that does not. It must hold every one of `words`."""
    lines = []
    for text in data.splitlines(keepends=True):
        if not text.startswith(b"#"):
            break
        lines.append(text)
    block = b"".join(lines)
    if not all(w.encode() in block for w in words):
        raise SystemExit(f"{name} no longer opens with the notice {words[0]!r}")
    return block


def reportlab_parts(d: Path) -> list[tuple[str, bytes]]:
    """reportlab's three third-party notices from the pinned wheel, checked against its pin first,
    and the pinned MIT text the QR encoder's notice names."""
    wheel = pinned_bytes(d, REPORTLAB_WHEEL)
    parts = []
    with zipfile.ZipFile(io.BytesIO(wheel)) as z:
        for name, words, what in REPORTLAB_NOTICES:
            block = leading_comment(z.read(name), name, words)
            parts.append((f"{REPORTLAB_WHEEL}: {name}, its leading comment ({what})", block))
    parts.append(
        (
            f"The MIT licence reportlab/graphics/barcode/qrencoder.py names ({MIT_TEXT})",
            pinned_bytes(d, MIT_TEXT),
        )
    )
    return parts


def scipy_head_notice(tree: Path, rel: str, words: tuple[str, ...]) -> bytes:
    path = tree / rel
    return hash_notice(path, words) if rel.endswith(".py") else head_notice(path, words)


def lines_notice(path: Path, first: int, last: int, words: tuple[str, ...]) -> bytes:
    """Lines first to last (counted from 1) of a source file, which must hold every one of
    `words`."""
    if not path.is_file():
        raise SystemExit(f"{path.name} is missing: its licence notice cannot be read")
    lines = path.read_text(encoding="utf-8").splitlines()[first - 1 : last]
    text = "\n".join(lines) + "\n"
    if len(lines) != last - first + 1 or not all(w in text for w in words):
        raise SystemExit(
            f"{path.name}: lines {first}-{last} no longer hold the notice {words[0]!r}"
        )
    return text.encode()


def sklearn_parts(tree: Path, d: Path) -> list[tuple[str, bytes]]:
    """LICENSES/scikit-learn.txt's parts, in order."""
    parts = [(f"scikit-learn {n}", (tree / n).read_bytes()) for n in SKLEARN_FILES]
    parts += [
        (f"scikit-learn {n}, lines {a}-{b}", lines_notice(tree / n, a, b, words))
        for n, a, b, words in SKLEARN_LINES
    ]
    parts += [(f"{what} ({name})", pinned_bytes(d, name)) for name, what in SKLEARN_PINNED]
    apache = f"wasi-libc-{LINE['WASI_LIBC_COMMIT']}-LICENSE-APACHE"  # the plain Apache-2.0 text
    parts.append(
        (
            f"Apache License 2.0, the full text, for sklearn/model_selection/_split.py ({apache})",
            pinned_bytes(d, apache),
        )
    )
    parts.append(
        ("scikit-learn's bundled datasets: their sources and terms", SKLEARN_DATA.encode())
    )
    return parts


def pdfminer_parts(tree: Path, d: Path) -> list[tuple[str, bytes]]:
    """LICENSES/pdfminer-six.txt's parts: its licence, the notices in its code, and the plain
    Apache-2.0 text _saslprep.py's notice names."""
    parts = [("pdfminer.six LICENSE", (tree / "LICENSE").read_bytes())]
    parts += [
        (f"pdfminer.six {n}, lines {a}-{b}", lines_notice(tree / n, a, b, words))
        for n, a, b, words in PDFMINER_NOTICES
    ]
    apache = f"wasi-libc-{LINE['WASI_LIBC_COMMIT']}-LICENSE-APACHE"  # the plain Apache-2.0 text
    parts.append(
        (
            f"Apache License 2.0, the full text, for pdfminer/_saslprep.py ({apache})",
            pinned_bytes(d, apache),
        )
    )
    return parts


def plotly_js_notices(path: Path) -> bytes:
    """plotly.min.js's head comment and every /*! comment its build keeps, the bundled libraries'
    notices, in order and byte for byte."""
    text = path.read_text(encoding="utf-8")
    head = text[: text.index("*/") + 2]
    kept = re.findall(r"/\*!.*?\*/", text, flags=re.S)
    if "plotly.js" not in head or "MIT" not in head or not any("maplibre" in k for k in kept):
        raise SystemExit(f"{path.name} no longer opens with its notice and keeps maplibre's")
    return ("\n\n".join([head, *kept]) + "\n").encode()


def plotly_parts(tree: Path, d: Path) -> list[tuple[str, bytes]]:
    """LICENSES/plotly.txt's parts: its licence, the notices in its colour modules and pypng,
    plotly.js's notices, the pinned texts two of them name, the Apache-2.0 text, and its datasets'
    sources."""
    parts = [("plotly LICENSE.txt", (tree / "LICENSE.txt").read_bytes())]
    parts += [
        (f"plotly {n}, lines {a}-{b}", lines_notice(tree / n, a, b, words))
        for n, a, b, words in PLOTLY_NOTICES
    ]
    parts.append((f"plotly {PLOTLY_JS}, its notices", plotly_js_notices(tree / PLOTLY_JS)))
    parts += [(f"{what} ({name})", pinned_bytes(d, name)) for name, what in PLOTLY_PINNED]
    apache = f"wasi-libc-{LINE['WASI_LIBC_COMMIT']}-LICENSE-APACHE"  # the plain Apache-2.0 text
    parts.append(
        (
            f"Apache License 2.0, the full text, for colorbrewer's colour schemes ({apache})",
            pinned_bytes(d, apache),
        )
    )
    parts.append(("plotly's datasets: their stated sources", PLOTLY_DATA.encode()))
    return parts


def dataset_copyright(tree: Path, name: str) -> str:
    """A statsmodels dataset module's COPYRIGHT string, read without running it, on one line."""
    path = tree / "statsmodels" / "datasets" / name / "data.py"
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "COPYRIGHT" for t in node.targets
        ):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                return " ".join(node.value.value.split())
    raise SystemExit(f"{path}: no COPYRIGHT string")


def statsmodels_parts(tree: Path, d: Path) -> list[tuple[str, bytes]]:
    """LICENSES/statsmodels.txt's parts, in order."""
    parts = [(f"statsmodels {n}", (tree / n).read_bytes()) for n in STATSMODELS_FILES]
    parts += [
        (f"statsmodels {n}, lines {a}-{b}", lines_notice(tree / n, a, b, words))
        for n, a, b, words in STATSMODELS_LINES
    ]
    parts += [(f"{what} ({name})", pinned_bytes(d, name)) for name, what in STATSMODELS_PINNED]
    shipped = []
    for name in STATSMODELS_DATASETS:
        terms = dataset_copyright(tree, name)
        if "public domain" not in terms.lower():
            raise SystemExit(f"statsmodels dataset {name}: its COPYRIGHT is not public domain")
        shipped.append(f"- {name}: {terms}\n")
    left = [
        f"- {name} (its module says: {dataset_copyright(tree, name)})\n"
        for name in STATSMODELS_LEFT_OUT
    ]
    data = (
        "statsmodels 0.15.0 bundles example datasets (statsmodels/datasets/), each module stating\n"
        "its own terms in COPYRIGHT; statsmodels' COPYRIGHTS.txt says they are not under its\n"
        "licence. This release packs the data files of these sixteen, unchanged, each stating\n"
        "public domain:\n\n" + "".join(shipped) + "\n"
        "The data files of these thirteen are not in this release, since their stated terms are\n"
        "not approved (their modules stay, and their loaders raise FileNotFoundError), and\n"
        "neither is any datasets/*/src/ folder, nor sandbox/rlsdata.txt (a table with no stated\n"
        "terms):\n\n" + "".join(left)
    )
    parts.append(("statsmodels' bundled datasets: their terms", data.encode()))
    return parts


def cairo_parts(b: Path, d: Path) -> list[tuple[str, bytes]]:
    """LICENSES/cairo.txt's parts: the MPL-1.1 election and where the source is, cairo's COPYING
    and the MPL-1.1 text, then the MIT-style notices of the files the sweep found."""
    tree = b / CAIRO_TOP
    election = (
        "cairo 1.18.6 is linked into python.wasm under the Mozilla Public License, version 1.1,\n"
        "one of the two licences cairo's COPYING offers for every file of the library. Its Source\n"
        "Code is the release tarball, unmodified, built by this release's recipe:\n"
        f"  {CAIRO_URL}\n"
        f"  SHA-256 {hashlib.sha256(pinned_bytes(d, CAIRO_TARBALL)).hexdigest()}\n"
    ).encode()
    parts = [
        ("cairo: the licence it is used under, and its source", election),
        ("cairo COPYING", (tree / "COPYING").read_bytes()),
        ("cairo COPYING-MPL-1.1", (tree / "COPYING-MPL-1.1").read_bytes()),
    ]
    parts += [
        (f"cairo {n}, its head comment", head_notice(tree / n, ("Copyright", "Permission")))
        for n in CAIRO_MIT_FILES
    ]
    return parts


def pixman_parts(b: Path) -> list[tuple[str, bytes]]:
    """LICENSES/pixman.txt's parts: its COPYING, then each compiled file's own notice."""
    tree = b / PIXMAN_TOP
    parts = [("pixman COPYING", (tree / "COPYING").read_bytes())]
    parts += [
        (f"pixman {n}, its head comment", head_notice(tree / n, ("Copyright", "Permission")))
        for n in PIXMAN_NOTICE_FILES
    ]
    return parts


def cairosvg_parts(b: Path, d: Path) -> list[tuple[str, bytes]]:
    """LICENSES/cairosvg.txt's parts: its LGPL-3.0 licence, the GPL-3.0 text it builds on, and the
    facts about its source and replacing it."""
    return [
        ("CairoSVG LICENSE (LGPL-3.0)", (b / CAIROSVG_TOP / "LICENSE").read_bytes()),
        (f"GNU General Public License 3.0, the full text ({GPL_TEXT})", pinned_bytes(d, GPL_TEXT)),
        ("CairoSVG in this release: its source, and using a modified one", CAIROSVG_FACTS.encode()),
    ]


# The crates the Rust library links, each with its licence file in its pinned .crate, the MIT side
# where a crate offers a choice. Step 52 writes the build graph cargo resolves for wasm32-wasip1
# (build/rust/linked-crates.txt); a crate there and not here, or here and not there, stops the
# build, so no notice is missed or stale.
PYO3_CRATES = (
    ("libc", "0.2.191", "LICENSE-MIT"),
    ("once_cell", "1.21.4", "LICENSE-MIT"),
    ("pyo3", "0.30.1", "LICENSE-MIT"),
    ("pyo3-ffi", "0.30.1", "LICENSE-MIT"),
)
# The crates pydantic-core links beyond PyO3's and the standard library's, each with its licence
# file in its pinned .crate: the MIT side where a crate offers a choice; Unicode-3.0 for ICU4X's
# crates (icu_*, litemap, tinystr, writeable, yoke, zerofrom, zerovec); Zlib for foldhash.
PYDANTIC_CORE_CRATES = (
    ("ahash", "0.8.12", "LICENSE-MIT"),
    ("aho-corasick", "1.1.3", "LICENSE-MIT"),
    ("arrayvec", "0.7.8", "LICENSE-MIT"),
    ("base64", "0.23.1", "LICENSE-MIT"),
    ("bitvec", "1.0.1", "LICENSE.txt"),
    ("cfg-if", "1.0.5", "LICENSE-MIT"),
    ("equivalent", "1.0.3", "LICENSE-MIT"),
    ("foldhash", "0.2.0", "LICENSE"),
    ("form_urlencoded", "1.2.3", "LICENSE-MIT"),
    ("funty", "2.0.0", "LICENSE.txt"),
    ("getrandom", "0.3.3", "LICENSE-MIT"),
    ("hex", "0.4.3", "LICENSE-MIT"),
    ("icu_collections", "1.5.0", "LICENSE"),
    ("icu_locid", "1.5.0", "LICENSE"),
    ("icu_locid_transform", "1.5.0", "LICENSE"),
    ("icu_locid_transform_data", "1.5.0", "LICENSE"),
    ("icu_normalizer", "1.5.0", "LICENSE"),
    ("icu_normalizer_data", "1.5.0", "LICENSE"),
    ("icu_properties", "1.5.1", "LICENSE"),
    ("icu_properties_data", "1.5.0", "LICENSE"),
    ("icu_provider", "1.5.0", "LICENSE"),
    ("idna", "1.1.0", "LICENSE-MIT"),
    ("idna_adapter", "1.2.0", "LICENSE-MIT"),
    ("indexmap", "2.14.2", "LICENSE-MIT"),
    ("itoa", "1.0.11", "LICENSE-MIT"),
    ("jiter", "0.18.0", "LICENSE"),
    ("lexical-parse-float", "1.0.6", "LICENSE-MIT"),
    ("lexical-parse-integer", "1.0.6", "LICENSE-MIT"),
    ("lexical-util", "1.0.7", "LICENSE-MIT"),
    ("litemap", "0.7.3", "LICENSE"),
    ("lru", "0.18.5", "LICENSE"),
    ("memchr", "2.8.3", "LICENSE-MIT"),
    ("num-bigint", "0.4.6", "LICENSE-MIT"),
    ("num-integer", "0.1.46", "LICENSE-MIT"),
    ("num-traits", "0.2.19", "LICENSE-MIT"),
    ("percent-encoding", "2.3.2", "LICENSE-MIT"),
    ("radium", "0.7.0", "LICENSE.txt"),
    ("regex", "1.13.1", "LICENSE-MIT"),
    ("regex-automata", "0.4.18", "LICENSE-MIT"),
    ("regex-syntax", "0.8.11", "LICENSE-MIT"),
    ("serde", "1.0.229", "LICENSE-MIT"),
    ("serde_core", "1.0.229", "LICENSE-MIT"),
    ("serde_json", "1.0.151", "LICENSE-MIT"),
    ("smallvec", "1.16.2", "LICENSE-MIT"),
    ("speedate", "0.18.0", "LICENSE"),
    ("stable_deref_trait", "1.2.0", "LICENSE-MIT"),
    ("strum", "0.28.0", "LICENSE"),
    ("tap", "1.0.1", "LICENSE.txt"),
    ("tinystr", "0.7.6", "LICENSE"),
    ("url", "2.5.9", "LICENSE-MIT"),
    ("utf16_iter", "1.0.5", "LICENSE-MIT"),
    ("utf8_iter", "1.0.4", "LICENSE-MIT"),
    ("uuid", "1.23.4", "LICENSE-MIT"),
    ("write16", "1.0.0", "LICENSE-MIT"),
    ("writeable", "0.5.5", "LICENSE"),
    ("wyz", "0.5.1", "LICENSE.txt"),
    ("yoke", "0.7.4", "LICENSE"),
    ("zerocopy", "0.8.25", "LICENSE-MIT"),
    ("zerofrom", "0.1.4", "LICENSE"),
    ("zerovec", "0.10.4", "LICENSE"),
    ("zmij", "1.0.6", "LICENSE-MIT"),
)
# The crates rpds-py links beyond pydantic-core's, PyO3's and the standard library's, each with
# its licence file in its pinned .crate: MIT for rpds and archery, the MIT side of triomphe's
# choice. smallvec, which rpds also links, is pydantic-core's already.
RPDS_PY_CRATES = (
    ("archery", "1.2.3", "LICENSE.md"),
    ("rpds", "1.2.1", "LICENSE.md"),
    ("triomphe", "0.1.16", "LICENSE-MIT"),
)
RPDS_PY_TOP = "rpds_py-2026.9.1"
# The JSON Schema metaschemas jsonschema-specifications carries are the JSON Schema
# specification's, under BSD-3-Clause, whose text its wheel does not carry; SPDX's text, from the
# same commit as the other texts, after a line naming the holder. SPDX's text opens with a template
# copyright line, which names the holder here in place of its placeholders.
BSD_3_TEXT = "spdx-31ba1a50-BSD-3-Clause.txt"
METASCHEMAS_HOLDER = (
    "jsonschema-specifications ships the JSON Schema metaschemas (jsonschema_specifications/"
    "schemas/), which are the JSON Schema specification's, Copyright the JSON Schema "
    "Specification Authors, under BSD-3-Clause:\n"
)
METASCHEMAS_TEMPLATE_LINE = b"Copyright (c) <year> <owner>."
METASCHEMAS_COPYRIGHT_LINE = b"Copyright (c) the JSON Schema Specification Authors."


def metaschemas_bsd_3_text(d: Path) -> bytes:
    """SPDX's BSD-3-Clause text with its template copyright line naming the metaschemas' holder."""
    text = pinned_bytes(d, BSD_3_TEXT)
    if text.count(METASCHEMAS_TEMPLATE_LINE) != 1:
        raise SystemExit(f"downloads/{BSD_3_TEXT} has no single template copyright line")
    return text.replace(METASCHEMAS_TEMPLATE_LINE, METASCHEMAS_COPYRIGHT_LINE)


# altair ships Vega-Lite's JSON schema and generates its schema modules from it, under Vega-Lite's
# BSD-3-Clause licence, pinned at the commit its tag v6.4.1 names. Two of its lines name code taken
# from mpld3 and from IPython, both BSD-3-Clause, and a third the types it copies from the
# dataframe interchange protocol's API, the Consortium for Python Data API Standards' work, under
# MIT; its wheel carries none of their texts. Each is SPDX's text, from the same commit as the
# other texts, after a line naming the holder, with SPDX's template copyright line naming that
# holder in place of its placeholders. A fourth line names altair_saver, the Altair developers' own
# project, under altair's licence.
VEGA_LITE_LICENSE = "vega-lite-d4492fea-LICENSE"
BSD_3_TEMPLATE_LINE = b"Copyright (c) <year> <owner>."
MIT_TEMPLATE_LINE = b"Copyright (c) <year> <copyright holders>"
ALTAIR_MPLD3 = (
    "altair/utils/server.py is adapted from mpld3, Copyright Jake Vanderplas, under BSD-3-Clause:\n"
)
MPLD3_COPYRIGHT_LINE = b"Copyright (c) Jake Vanderplas."
ALTAIR_IPYTHON = (
    "altair/utils/mimebundle.py's _pngxy is taken from IPython, Copyright The IPython Development "
    "Team, under BSD-3-Clause:\n"
)
IPYTHON_COPYRIGHT_LINE = b"Copyright (c) The IPython Development Team."
ALTAIR_DATAFRAME_API = (
    "altair/utils/_dfi_types.py's types are copied, as its first lines say, from the dataframe "
    "interchange protocol's API (data-apis.org/dataframe-protocol), the Consortium for Python Data "
    "API Standards' dataframe-api, Copyright the Consortium for Python Data API Standards "
    "contributors, under MIT:\n"
)
DATAFRAME_API_COPYRIGHT_LINE = (
    b"Copyright (c) the Consortium for Python Data API Standards contributors"
)
# fpdf2's RC4 code names manojpandey/rc4 as MIT; its licence file was not read, so its notice is
# SPDX's MIT text, which the line names, its copyright line naming the project the line names.
FPDF2_ARC4 = (
    "fpdf/encryption.py's ARC4 class is based, as its docstring above says, on "
    "github.com/manojpandey/rc4, which it names as MIT-licensed. That project's licence file was "
    "not read, so the holder below is the project as the line names it. The MIT licence's text:\n"
)
ARC4_COPYRIGHT_LINE = b"Copyright (c) the authors of github.com/manojpandey/rc4"


def holder_text(d: Path, name: str, template: bytes, holder: bytes) -> bytes:
    """A pinned SPDX text with its one template copyright line naming the holder in its place."""
    text = pinned_bytes(d, name)
    if text.count(template) != 1:
        raise SystemExit(f"downloads/{name} has no single template copyright line")
    return text.replace(template, holder)


# The crates python-calamine links beyond the other tables', each with its licence file in its
# pinned .crate: the MIT side where a crate offers a choice (byteorder's is Unlicense OR MIT);
# encoding_rs's code is MIT and its index tables, derived from the WHATWG Encoding Standard's data,
# BSD-3-Clause; Zlib for zlib-rs; Apache-2.0 alone for zopfli, with its contributors' list.
# pyo3-file ships no licence file: it is offered under MIT among others, and its notice is SPDX's
# MIT text with its manifest's author.
CALAMINE_CRATES = (
    ("atoi_simd", "0.18.1", "LICENSE-MIT"),
    ("bumpalo", "3.20.3", "LICENSE-MIT"),
    ("byteorder", "1.5.0", "LICENSE-MIT"),
    ("calamine", "0.39.0", "LICENSE-MIT.md"),
    ("cfb", "0.16.0", "LICENSE"),
    ("chrono", "0.4.45", "LICENSE.txt"),
    ("codepage", "0.1.3", "COPYRIGHT"),
    ("codepage", "0.1.3", "LICENSE-MIT"),
    ("crc32fast", "1.5.4", "LICENSE-MIT"),
    ("debug_unsafe", "0.1.4", "LICENSE-MIT"),
    ("encoding_rs", "0.8.44", "COPYRIGHT"),
    ("encoding_rs", "0.8.44", "LICENSE-MIT"),
    ("encoding_rs", "0.8.44", "LICENSE-WHATWG"),
    ("fast-float2", "0.2.4", "LICENSE-MIT"),
    ("flate2", "1.1.10", "LICENSE-MIT"),
    ("fnv", "1.0.7", "LICENSE-MIT"),
    ("getrandom", "0.4.3", "LICENSE-MIT"),
    ("log", "0.4.35", "LICENSE-MIT"),
    ("pyo3-file", "0.18.0", None),
    ("quick-xml", "0.42.0", "LICENSE-MIT.md"),
    ("scopeguard", "1.2.0", "LICENSE-MIT"),
    ("simd-adler32", "0.3.10", "LICENSE.md"),
    ("typed-path", "0.13.0", "LICENSE-MIT"),
    ("web-time", "1.1.0", "LICENSE-MIT"),
    ("zip", "9.2.2", "LICENSE"),
    ("zlib-rs", "0.6.8", "LICENSE"),
    ("zopfli", "0.8.4", "COPYING"),
    ("zopfli", "0.8.4", "CONTRIBUTORS"),
)
CALAMINE_TOP = "python_calamine-0.10.0"
# The standard library's own crates for wasm32-wasip1, read from rust-src's vendor folder (pinned
# by rust-src's SHA-256). wasip1 ships no licence file: it is offered under MIT among others, and
# its notice is SPDX's MIT text with the crate's repository named.
STD_CRATES = (
    ("cfg-if", "1.0.4", "LICENSE-MIT"),
    ("hashbrown", "0.17.1", "LICENSE-MIT"),
    ("libc", "0.2.189", "LICENSE-MIT"),
    ("rustc-demangle", "0.1.28", "LICENSE-MIT"),
    ("wasip1", "1.0.0", None),
)
SPDX_MIT = "spdx-31ba1a50-MIT.txt"
RUST_STD_WASIP1 = "rust-std-1.100.0-wasm32-wasip1.tar.xz"


def crate_file(d: Path, name: str, version: str, member: str) -> bytes:
    """One file of a pinned crate, read from its bytes once they match the pin."""
    with tarfile.open(fileobj=io.BytesIO(pinned_bytes(d, f"{name}-{version}.crate"))) as t:
        f = t.extractfile(f"{name}-{version}/{member}")
        if f is None:
            raise SystemExit(f"{name}-{version}.crate holds no {member}")
        return f.read()


def linked_crates(b: Path) -> set[tuple[str, str]]:
    """(name, version) of each crate step 52's build graph names."""
    path = b / "rust" / "linked-crates.txt"
    if not path.is_file():
        raise SystemExit("build/rust/linked-crates.txt is missing: run step 52")
    return {tuple(line.split()) for line in path.read_text().splitlines() if line.strip()}


def rust_parts(b: Path, d: Path) -> list[tuple[str, bytes]]:
    """Rust's standard library: its licence and copyright files, its own crates' notices."""
    with tarfile.open(fileobj=io.BytesIO(pinned_bytes(d, RUST_STD_WASIP1))) as t:
        top = RUST_STD_WASIP1.removesuffix(".tar.xz")
        parts = [
            (f"{RUST_STD_WASIP1}: {n}", t.extractfile(f"{top}/{n}").read())
            for n in ("LICENSE-MIT", "COPYRIGHT")
        ]
    doc = b / "tools" / "rust" / "share" / "doc" / "rust" / "COPYRIGHT-library.html"
    parts.append(("Rust's share/doc/rust/COPYRIGHT-library.html", doc.read_bytes()))
    vendor = b / "tools" / "rust" / "lib" / "rustlib" / "src" / "rust" / "library" / "vendor"
    for name, version, member in STD_CRATES:
        if member is None:
            line = f"{name} {version}, which ships no licence file, under MIT:\n"
            parts.append(
                (f"{name} {version} (SPDX's MIT text)", line.encode() + pinned_bytes(d, SPDX_MIT))
            )
        else:
            parts.append(
                (f"{name} {version} {member}", (vendor / f"{name}-{version}" / member).read_bytes())
            )
    return parts


def pydantic_core_parts(b: Path, d: Path) -> list[tuple[str, bytes]]:
    """pydantic-core's own MIT licence, then each crate it links beyond PyO3's and std's."""
    own = [("pydantic-core LICENSE", (b / "pydantic_core-2.50.4" / "LICENSE").read_bytes())]
    return own + [(f"{n} {v} {m}", crate_file(d, n, v, m)) for n, v, m in PYDANTIC_CORE_CRATES]


def rpds_py_parts(root: Path, b: Path, d: Path) -> list[tuple[str, bytes]]:
    """rpds-py's own MIT licence, what its carried patches change, then each crate it links
    beyond pydantic-core's and PyO3's."""
    own = [
        ("rpds-py LICENSE", (b / RPDS_PY_TOP / "LICENSE").read_bytes()),
        ("rpds-py, as this build compiles it", modified_notice(root, RPDS_PY_TOP)),
    ]
    return own + [(f"{n} {v} {m}", crate_file(d, n, v, m)) for n, v, m in RPDS_PY_CRATES]


def calamine_parts(root: Path, b: Path, d: Path) -> list[tuple[str, bytes]]:
    """python-calamine's own MIT licence and what its carried patches change, then each crate it
    links beyond the other tables'."""
    parts = [
        ("python-calamine LICENSE", (b / CALAMINE_TOP / "LICENSE").read_bytes()),
        ("python-calamine, as this build compiles it", modified_notice(root, CALAMINE_TOP)),
    ]
    for name, version, member in CALAMINE_CRATES:
        if member is not None:
            parts.append((f"{name} {version} {member}", crate_file(d, name, version, member)))
            continue
        manifest = crate_file(d, name, version, "Cargo.toml").decode()
        found = re.search(r"^authors = \[(.*)\]$", manifest, re.M)
        if found is None:
            raise SystemExit(f"{name}-{version}.crate: its Cargo.toml names no authors")
        authors = ", ".join(re.findall(r'"([^"<]+?)\s*(?:<[^>]*>)?"', found[1]))
        line = f"{name} {version}, by {authors}, which ships no licence file, under MIT:\n"
        parts.append(
            (f"{name} {version} (SPDX's MIT text)", line.encode() + pinned_bytes(d, SPDX_MIT))
        )
    return parts


# Each crate table, by the component whose notice holds its crates' parts.
CRATE_TABLES = {
    "pyo3": PYO3_CRATES,
    "pydantic-core": PYDANTIC_CORE_CRATES,
    "rpds-py": RPDS_PY_CRATES,
    "python-calamine": CALAMINE_CRATES,
    "rust": STD_CRATES,
}


def crate_lines() -> list[str]:
    """MANIFEST's line for each crate the set links, naming the notice that holds its part, so
    the shipped set can be checked crate by crate. A crate with several licence files in its
    table has one line."""
    return sorted(
        {
            f"x-rust-crate {name} {version} {component}"
            for component, table in CRATE_TABLES.items()
            for name, version, _ in table
        }
    )


def version_parts(component: str, parts: list[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    """A package's notice parts, opened by one that names the package and the version this set
    ships, so a notice left from another build is found. A library no package line names keeps
    its parts as they are."""
    versions = {NOTICE_NAMES.get(name, name): v for name, v in PACKAGES.items()}
    if component not in versions:
        return parts
    label = f"{component} {versions[component]}"
    return [(label, f"The notices of {label}, the version this set ships.\n".encode()), *parts]


def crate_notice_errors(b: Path) -> list[str]:
    """The notice tables against step 52's build graph: one name each way."""
    tables = PYO3_CRATES + PYDANTIC_CORE_CRATES + RPDS_PY_CRATES + CALAMINE_CRATES + STD_CRATES
    ours = {(n, v) for n, v, _ in tables}
    graph = linked_crates(b)
    out = [f"{n} {v} is linked and has no notice" for n, v in sorted(graph - ours)]
    out += [f"{n} {v} has a notice and is not linked" for n, v in sorted(ours - graph)]
    return out


def modified_notice(root: Path, top: str) -> bytes:
    """One line per carried patch of a tree: the files it changes, read from the patch itself,
    the patch's path and what it does; then that the rest is compiled as released."""
    lines = []
    for patch in sorted((root / "recipes" / "patches" / top).glob("[0-9][0-9][0-9][0-9]-*.patch")):
        rel = patch.relative_to(root).as_posix()
        if rel not in MODIFIED:
            raise SystemExit(f"{rel}: no line in MODIFIED says what it changes")
        files = re.findall(r"^\+\+\+ b/(\S+)$", patch.read_text(), re.M)
        if not files:
            raise SystemExit(f"{rel}: changes no file")
        lines.append(
            f"This build modifies {', '.join(files)} with {rel} ({MODIFIED[rel]}); "
            "the module is otherwise compiled as released.\n"
        )
    if not lines:
        raise SystemExit(f"recipes/patches/{top}: no carried patch, so no modification notice")
    return "".join(lines).encode()


def member_lines(z: zipfile.ZipFile, member: str, first: int, last: int, words: tuple[str, ...]):
    """Lines first to last (counted from 1) of a wheel's member, which must hold every one of
    `words`."""
    lines = z.read(member).decode("utf-8").splitlines()[first - 1 : last]
    text = "\n".join(lines) + "\n"
    if len(lines) != last - first + 1 or not all(w in text for w in words):
        raise SystemExit(f"{member}: lines {first}-{last} no longer hold the notice {words[0]!r}")
    return text.encode()


def pure_notice_parts(d: Path, pkg: str) -> list[tuple[str, bytes]]:
    """A pure package's notices beyond its wheel's licence files, from its pinned wheel."""
    wheel = WHEELS[pkg]
    with zipfile.ZipFile(io.BytesIO(pinned_bytes(d, wheel))) as z:
        return [
            (f"{wheel}: {m}, lines {a}-{b}", member_lines(z, m, a, b, words))
            for m, a, b, words in PURE_NOTICES[pkg]
        ]


def rich_parts(d: Path) -> list[tuple[str, bytes]]:
    """rich's notices beyond its licence: its lines naming what it takes, the licences of
    wcwidth and PyFilesystem2, and tqdm's."""
    parts = pure_notice_parts(d, "rich")
    for project, wheel in RICH_TAKEN.items():
        parts += [
            (f"{project}'s licence, {label}", data) for label, data in wheel_licences(d / wheel)
        ]
    parts += [(f"tqdm's licence, {label}", data) for label, data in wheel_licences(d / TQDM_WHEEL)]
    return parts


def faker_parts(d: Path) -> list[tuple[str, bytes]]:
    """Faker's notices beyond its licence: its data's terms, the lines that state them, and the
    texts they name."""
    with tarfile.open(fileobj=io.BytesIO(pinned_bytes(d, TEXT_UNIDECODE))) as tar:
        member = tar.extractfile(TEXT_UNIDECODE_LICENSE)
        if member is None:
            raise SystemExit(f"{TEXT_UNIDECODE}: no {TEXT_UNIDECODE_LICENSE}")
        unidecode = member.read()
    if b"Artistic License" not in unidecode:
        raise SystemExit(f"{TEXT_UNIDECODE_LICENSE} no longer holds the Artistic License")
    return [
        ("Faker's third-party data: its terms", FAKER_DATA.encode()),
        *pure_notice_parts(d, "faker"),
        (f"text-unidecode's licence ({TEXT_UNIDECODE}: {TEXT_UNIDECODE_LICENSE})", unidecode),
        (f"The MIT licence, for randomcolor-py ({MIT_TEXT})", pinned_bytes(d, MIT_TEXT)),
    ]


def pygments_parts(d: Path) -> list[tuple[str, bytes]]:
    """Pygments' notices beyond its licence: its AUTHORS, which its licence names, the Robot
    Framework lexer's Apache-2.0 notice with that licence's text, the Solarized style's, the
    terminal formatter's line naming xterm256-conv, and the TOML lexer's tomllib, under PSF."""
    apache = f"wasi-libc-{LINE['WASI_LIBC_COMMIT']}-LICENSE-APACHE"  # the plain Apache-2.0 text
    wheel = WHEELS["pygments"]
    with zipfile.ZipFile(io.BytesIO(pinned_bytes(d, wheel))) as z:
        authors = z.read("pygments-2.21.0.dist-info/licenses/AUTHORS")
    return [
        (f"{wheel}: pygments-2.21.0.dist-info/licenses/AUTHORS", authors),
        *pure_notice_parts(d, "pygments"),
        ("pygments/lexers/configs.py and CPython's tomllib", PYGMENTS_TOMLLIB_NOTICE.encode()),
        (
            f"Apache License 2.0, the full text, for pygments/lexers/robotframework.py ({apache})",
            pinned_bytes(d, apache),
        ),
        (f"The MIT licence, for the Solarized style ({MIT_TEXT})", pinned_bytes(d, MIT_TEXT)),
    ]


def folium_parts(b: Path) -> list[tuple[str, bytes]]:
    """folium's notice from its sdist's tree: its licence and the adapted plugin's line."""
    tree = b / FOLIUM_TOP
    return [("folium LICENSE.txt", (tree / "LICENSE.txt").read_bytes())] + [
        (f"folium {n}, lines {a}-{c}", lines_notice(tree / n, a, c, words))
        for n, a, c, words in FOLIUM_NOTICES
    ]


def branca_parts(b: Path, d: Path) -> list[tuple[str, bytes]]:
    """branca's notice from its sdist's tree: its licence, its colour schemes' sources, and the
    Apache-2.0 text ColorBrewer's terms name."""
    apache = f"wasi-libc-{LINE['WASI_LIBC_COMMIT']}-LICENSE-APACHE"  # the plain Apache-2.0 text
    return [
        ("branca LICENSE.txt", (b / BRANCA_TOP / "LICENSE.txt").read_bytes()),
        ("branca's colour schemes: their sources and terms", BRANCA_DATA.encode()),
        (
            f"Apache License 2.0, the full text, for ColorBrewer's colour schemes ({apache})",
            pinned_bytes(d, apache),
        ),
    ]


def holidays_parts(b: Path, root: Path) -> list[tuple[str, bytes]]:
    """holidays' notice from its sdist's tree: its licence, its contributors, the Thai calendar's
    line, and what its carried patch changes."""
    tree = b / HOLIDAYS_TOP
    return [
        ("holidays LICENSE", (tree / "LICENSE").read_bytes()),
        ("holidays CONTRIBUTORS", (tree / "CONTRIBUTORS").read_bytes()),
        *[
            (f"holidays {n}, lines {a}-{c}", lines_notice(tree / n, a, c, words))
            for n, a, c, words in HOLIDAYS_NOTICES
        ],
        ("holidays, as this build ships it", modified_notice(root, HOLIDAYS_TOP)),
    ]


def altair_parts(d: Path) -> list[tuple[str, bytes]]:
    """altair's notices beyond its licence: its lines naming the code it adapts or copies,
    Vega-Lite's licence for the schema it ships and generates its schema modules from, the
    BSD-3-Clause text for mpld3 and for IPython, and the MIT text for the dataframe interchange
    protocol's types, each naming its holder."""
    return [
        *pure_notice_parts(d, "altair"),
        (
            f"Vega-Lite's licence, for altair/vegalite/v6/schema/ ({VEGA_LITE_LICENSE})",
            pinned_bytes(d, VEGA_LITE_LICENSE),
        ),
        (
            f"mpld3, for altair/utils/server.py (SPDX's {BSD_3_TEXT})",
            ALTAIR_MPLD3.encode()
            + holder_text(d, BSD_3_TEXT, BSD_3_TEMPLATE_LINE, MPLD3_COPYRIGHT_LINE),
        ),
        (
            f"IPython, for altair/utils/mimebundle.py's _pngxy (SPDX's {BSD_3_TEXT})",
            ALTAIR_IPYTHON.encode()
            + holder_text(d, BSD_3_TEXT, BSD_3_TEMPLATE_LINE, IPYTHON_COPYRIGHT_LINE),
        ),
        (
            f"dataframe-api, for altair/utils/_dfi_types.py (SPDX's {SPDX_MIT})",
            ALTAIR_DATAFRAME_API.encode()
            + holder_text(d, SPDX_MIT, MIT_TEMPLATE_LINE, DATAFRAME_API_COPYRIGHT_LINE),
        ),
    ]


def fpdf2_parts(b: Path, d: Path) -> list[tuple[str, bytes]]:
    """LICENSES/fpdf2.txt's parts, from its sdist's tree: its LGPL-3.0 licence, the GPL-3.0 text it
    builds on, its RC4 code's lines with the MIT text they name, its colour profile's terms, and
    the facts about its source, its recorded change and replacing it, last."""
    tree = b / FPDF2_TOP
    return [
        ("fpdf2 LICENSE (LGPL-3.0)", (tree / "LICENSE").read_bytes()),
        (f"GNU General Public License 3.0, the full text ({GPL_TEXT})", pinned_bytes(d, GPL_TEXT)),
        *[
            (f"fpdf2 {n}, lines {a}-{c}", lines_notice(tree / n, a, c, words))
            for n, a, c, words in FPDF2_NOTICES
        ],
        (
            f"The MIT licence, for fpdf/encryption.py's ARC4 class ({SPDX_MIT})",
            FPDF2_ARC4.encode() + holder_text(d, SPDX_MIT, MIT_TEMPLATE_LINE, ARC4_COPYRIGHT_LINE),
        ),
        ("fpdf2 in this release: its source, and using a modified one", FPDF2_FACTS.encode()),
    ]


def xyzservices_parts(d: Path) -> list[tuple[str, bytes]]:
    """xyzservices' notice beyond its licence: its README's lines on leaflet-providers' data, and
    the BSD-2-Clause text they name."""
    return [
        *pure_notice_parts(d, "xyzservices"),
        (
            f"BSD 2-Clause License, the full text, for leaflet-providers ({BSD_2_TEXT})",
            pinned_bytes(d, BSD_2_TEXT),
        ),
    ]


def icalendar_parts(d: Path) -> list[tuple[str, bytes]]:
    """icalendar's notice beyond its licence: its Windows-to-IANA table, which is CLDR's data, with
    the Unicode License V3 that CLDR's data is under, and its function copied in the main from
    python-dateutil, whose own notice the release carries."""
    return [
        *pure_notice_parts(d, "icalendar"),
        (f"Unicode License V3, CLDR's terms ({UNICODE_TERMS})", pinned_bytes(d, UNICODE_TERMS)),
        ("icalendar's lines from python-dateutil", ICALENDAR_DATEUTIL.encode()),
    ]


def main() -> None:
    root = Path(sys.argv[1]).resolve()
    b, d = root / "build", root / "downloads"
    untracked = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "ls-files",
            "--others",
            "--exclude-standard",
            "recipes",
            "scripts",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    if untracked:
        raise SystemExit(f"untracked recipe files (stage them first): {', '.join(untracked)}")

    new, final = b / "artifacts.new", b / "artifacts"
    _remove(new)
    (new / "LICENSES").mkdir(parents=True)
    for name in ("python.wasm", "python-snapshot.wasm", "python-stdlib.zip"):
        shutil.copyfile(b / "out" / name, new / name)

    cp, np_src, pd_src = b / f"Python-{PYTHON}", b / "numpy-2.5.4", b / "pandas-3.1.0"
    numpy_files = tomllib.loads((np_src / "pyproject.toml").read_text())["project"]["license-files"]
    licences = {
        "cpython": [
            ("CPython LICENSE", (cp / "LICENSE").read_bytes()),
            ("CPython Doc/license.rst", (cp / "Doc" / "license.rst").read_bytes()),
            # HACL* (hashlib's hashes) is compiled in and license.rst does not cover it; its MIT
            # notice is the header comment of each of its files.
            ("CPython Modules/_hacl (HACL*), the header of Hacl_Hash_SHA2.h", hacl_notice(cp)),
        ],
        "numpy": [(f"numpy {f}", (np_src / f).read_bytes()) for f in numpy_files],
        "pandas": [("pandas LICENSE", (pd_src / "LICENSE").read_bytes())]
        + [
            (f"pandas LICENSES/{p.name}", p.read_bytes())
            for p in licence_files(pd_src / "LICENSES")
        ]
        # fast_float, which pandas' CSV tokenizer compiles in, ships its licences in its vendored
        # folder, and pandas' own license-files names them there.
        + [
            (f"pandas {p.relative_to(pd_src).as_posix()}", p.read_bytes())
            for p in sorted(pd_src.glob("subprojects/fast_float-*/LICENSE-*"))
        ],
        "zlib": [("zlib LICENSE", (b / "zlib-1.3.2" / "LICENSE").read_bytes())],
        "bzip2": [("bzip2 LICENSE", (b / "bzip2-1.0.8" / "LICENSE").read_bytes())],
        # Only liblzma is linked, and its files are 0BSD (COPYING says which parts are which).
        "xz": [(f"xz {n}", (b / "xz-5.8.4" / n).read_bytes()) for n in ("COPYING", "COPYING.0BSD")],
        "sqlite": [("SQLite sqlite3.h, its header comment", sqlite_notice(b))],
        # zstd is BSD-3-Clause or GPLv2 at the user's choice, and the set takes BSD-3-Clause, so
        # its LICENSE ships and its COPYING (GPLv2) does not. The dictionary builder's suffix
        # sorter is Yuta Mori's libdivsufsort-lite, under MIT, whose notice heads its file.
        "zstd": [
            (
                "zstd LICENSE (BSD-3-Clause, the side of its dual licence this set takes)",
                (b / "zstd-1.5.7" / "LICENSE").read_bytes(),
            ),
            (
                "zstd lib/dictBuilder/divsufsort.c (libdivsufsort-lite), its head comment",
                head_notice(b / "zstd-1.5.7" / "lib" / "dictBuilder" / "divsufsort.c", ZSTD_MIT),
            ),
        ],
        # FreeType's BDF and PCF drivers are built, so their notices ship.
        "freetype": [
            (f"FreeType {n}", (b / "freetype-2.14.3" / n).read_bytes())
            for n in ("LICENSE.TXT", "docs/FTL.TXT", "src/bdf/README", "src/pcf/README")
        ],
        "harfbuzz": [
            (f"HarfBuzz {n}", (b / "harfbuzz-14.1.0" / n).read_bytes())
            for n in ("COPYING", "src/ms-use/COPYING")
        ]
        + [(f"Unicode's data terms ({UNICODE_TERMS})", pinned_bytes(d, UNICODE_TERMS))],
        "sheenbidi": [("SheenBidi LICENSE", (b / "SheenBidi-3.0.0" / "LICENSE").read_bytes())],
        "libraqm": [("libraqm COPYING", (b / "libraqm-0.10.5" / "COPYING").read_bytes())],
        "matplotlib": [
            (f"matplotlib LICENSE/{p.name}", p.read_bytes())
            for p in licence_files(b / "matplotlib-3.11.2" / "LICENSE")
        ]
        + [(f"matplotlib {n}", (b / "matplotlib-3.11.2" / n).read_bytes()) for n in MPL_NOTICES],
        "pillow": [("Pillow LICENSE", (b / "pillow-13.0.0" / "LICENSE").read_bytes())],
        "kiwisolver": [("kiwisolver LICENSE", (b / "kiwisolver-1.5.1" / "LICENSE").read_bytes())],
        # contourpy's licence and GIST's notice for its mpl2005 code; qhull's
        # licence now that it is linked
        "contourpy": [
            ("contourpy LICENSE", (b / "contourpy-1.4.0" / "LICENSE").read_bytes()),
            (
                f"matplotlib {CONTOURPY_GIST_NOTICE} (GIST's notice, for contourpy's mpl2005 code)",
                (b / "matplotlib-3.11.2" / CONTOURPY_GIST_NOTICE).read_bytes(),
            ),
        ],
        "qhull": [("Qhull COPYING.txt", (b / "qhull-8.0.2" / "COPYING.txt").read_bytes())],
        # libjpeg-turbo's BSD-3-Clause terms and the IJG License, which covers the libjpeg API
        # library linked here; its SIMD code, under zlib's terms, is not compiled.
        "libjpeg-turbo": [
            (f"libjpeg-turbo {n}", (b / "libjpeg-turbo-3.2.0" / n).read_bytes())
            for n in ("LICENSE.md", "README.ijg")
        ],
        "libxml2": [("libxml2 Copyright", (b / "libxml2-2.15.4" / "Copyright").read_bytes())]
        + [
            (f"libxml2 {n}, its head comment", head_notice(b / "libxml2-2.15.4" / n, words))
            for n, words in LIBXML2_NOTICES
        ],
        "libxslt": [("libxslt Copyright", (b / "libxslt-1.1.45" / "Copyright").read_bytes())],
        "lxml": [(f"lxml {n}", (b / "lxml-6.1.3" / n).read_bytes()) for n in LXML_NOTICES],
        # Apache-2.0 headed by its CNRI derivation, then the modified file
        "regex": [
            ("regex LICENSE.txt", (b / "regex-2026.9.29" / "LICENSE.txt").read_bytes()),
            ("regex, as this build compiles it", modified_notice(root, "regex-2026.9.29")),
        ],
        "scipy": [(f"scipy {n}", (b / "scipy-1.18.1" / n).read_bytes()) for n in SCIPY_NOTICES]
        + [
            (f"scipy {n}, its head comment", scipy_head_notice(b / "scipy-1.18.1", n, words))
            for n, words in SCIPY_HEAD_NOTICES
        ],
        "openblas": [
            (f"OpenBLAS {n}", (b / "OpenBLAS-0.3.34" / n).read_bytes()) for n in OPENBLAS_NOTICES
        ],
        "scikit-learn": sklearn_parts(b / SKLEARN_TOP, d),
        "statsmodels": statsmodels_parts(b / STATSMODELS_TOP, d),
        **{pkg: wheel_licences(d / wheel) for pkg, wheel in WHEELS.items()},
        # the sdists' notices from their trees
        "pyyaml": [("PyYAML LICENSE", (b / "pyyaml-6.0.3" / "LICENSE").read_bytes())],
        "markupsafe": [
            ("MarkupSafe LICENSE.txt", (b / "markupsafe-3.0.4" / "LICENSE.txt").read_bytes())
        ],
        # networkx from its sdist, its notice from its tree
        "networkx": [("NetworkX LICENSE.txt", (b / "networkx-3.7" / "LICENSE.txt").read_bytes())],
        # seaborn from its sdist, its licence and its five vendored ones
        "seaborn": [
            (f"seaborn {n}", (b / "seaborn-0.13.2" / n).read_bytes()) for n in SEABORN_NOTICES
        ],
        # python-docx and python-pptx from their sdists, each its notice from its tree
        "python-docx": [
            ("python-docx LICENSE", (b / "python_docx-1.2.0" / "LICENSE").read_bytes())
        ],
        "python-pptx": [
            ("python-pptx LICENSE", (b / "python_pptx-1.0.2" / "LICENSE").read_bytes())
        ],
        "pdfminer-six": pdfminer_parts(b / PDFMINER_TOP, d),
        "plotly": plotly_parts(b / PLOTLY_TOP, d),
        # folium and branca from their sdists, each its notices from its tree
        "folium": folium_parts(b),
        "branca": branca_parts(b, d),
        "holidays": holidays_parts(b, root),
        # fpdf2 from its sdist, under LGPL-3.0, its source in the zip
        "fpdf2": fpdf2_parts(b, d),
        "xarray": [("xarray LICENSE", (b / XARRAY_TOP / "LICENSE").read_bytes())]
        + [
            (f"xarray licenses/{p.name}", p.read_bytes())
            for p in licence_files(b / XARRAY_TOP / "licenses")
        ],
        # SVG to PNG through cairo
        "cairo": cairo_parts(b, d),
        "pixman": pixman_parts(b),
        "libpng": [("libpng LICENSE", (b / "libpng-1.6.59" / "LICENSE").read_bytes())],
        # MIT No Attribution; its closure allocator (src/c/malloc_closure.h) is CPython's, under
        # the PSF licence LICENSES/cpython.txt holds
        "cffi": [
            ("cffi LICENSE", (b / "cffi-2.1.1" / "LICENSE").read_bytes()),
            ("cffi src/c/malloc_closure.h", CFFI_CLOSURE_NOTICE.encode()),
        ],
        "cairocffi": [("cairocffi LICENSE", (b / "cairocffi-1.7.1" / "LICENSE").read_bytes())],
        "cairosvg": cairosvg_parts(b, d),
        "rust": rust_parts(b, d),
        "pyo3": [(f"{n} {v} {m}", crate_file(d, n, v, m)) for n, v, m in PYO3_CRATES],
        "pydantic-core": pydantic_core_parts(b, d),
        "rpds-py": rpds_py_parts(root, b, d),
        "python-calamine": calamine_parts(root, b, d),
        "wasi-libc": [(name, pinned_bytes(d, name)) for name in WASI_LIBC],
        "llvm-runtimes": [(name, pinned_bytes(d, name)) for name in LLVM],
    }
    crate_errors = crate_notice_errors(b)
    if crate_errors:
        raise SystemExit("the Rust library's crates and their notices: " + "; ".join(crate_errors))
    tqdm_source = pinned_bytes(d, TQDM_WHEEL)
    (new / "LICENSES" / TQDM_SOURCE).write_bytes(tqdm_source)
    licences["tqdm"] += [
        (f"Mozilla Public License 2.0, the full text ({MPL_TEXT})", pinned_bytes(d, MPL_TEXT)),
        ("tqdm source", tqdm_source_part(tqdm_source)),
    ]
    with zipfile.ZipFile(io.BytesIO(pinned_bytes(d, SYMPY_WHEEL))) as z:
        licences["sympy"].append((f"{SYMPY_WHEEL}: {SYMPY_NESTED}", z.read(SYMPY_NESTED)))
    licences["reportlab"] += reportlab_parts(d)
    licences["rich"] += rich_parts(d)
    licences["markdown-it-py"] += pure_notice_parts(d, "markdown-it-py")
    licences["pygments"] += pygments_parts(d)
    licences["faker"] += faker_parts(d)
    licences["xyzservices"] += xyzservices_parts(d)
    licences["altair"] += altair_parts(d)
    licences["jsonschema-specifications"].append(
        (
            f"the JSON Schema metaschemas (SPDX's {BSD_3_TEXT})",
            METASCHEMAS_HOLDER.encode() + metaschemas_bsd_3_text(d),
        )
    )
    licences["icalendar"] += icalendar_parts(d)
    for component, parts in licences.items():
        if not parts:
            raise SystemExit(f"no licence text found for {component}")
        (new / "LICENSES" / f"{component}.txt").write_bytes(notice(version_parts(component, parts)))

    pins = [
        line.split()
        for line in (d / "SHA256SUMS").read_text().splitlines()
        if line.strip() and line.split()[1] not in RESEARCH_PINS
    ]
    tracked = subprocess.run(
        ["git", "-C", str(root), "ls-files", "recipes", "scripts"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    recipes = sorted(f for f in tracked if not Path(f).name.startswith("bench_"))
    wizer = (b / "out" / "wizer-command.txt").read_text().strip()
    manifest = [f"python {PYTHON}"]
    manifest += [f"package {name} {version}" for name, version in PACKAGES.items()]
    manifest += [f"pin {sha} {name}" for sha, name in pins]
    manifest += [f"recipe {sha256(root / f)} {f}" for f in recipes]
    manifest += [
        # The pin lines are every supported build host's inputs, not only this build's: each host
        # builds the same bytes, so MANIFEST is the same file from any of them.
        "x-pins every-supported-build-host",
        f"x-wizer {wizer}",
        f"x-rust {LINE['RUST_VERSION']} panic={LINE['RUST_PANIC']}",
        *crate_lines(),
        f"x-source-date-epoch {os.environ['SOURCE_DATE_EPOCH']}",
        f"x-host-features {host_features((root / HOST_FEATURES_RECIPE).read_text())}",
        f"x-preimport {preimport_list((root / PREIMPORT_RECIPE).read_text())}",
        *snapshot_package_lines(
            snapshot_packages((root / SNAPSHOT_PACKAGES_RECIPE).read_text(), PACKAGES)
        ),
        f"x-snapshot-zip {sha256(new / 'python-stdlib.zip')}",
    ]
    (new / "MANIFEST").write_text("\n".join(manifest) + "\n")

    drop_litter(new)
    files = listed_files(new)
    (new / "SHA256SUMS").write_text(
        "".join(f"{sha256(p)}  {p.relative_to(new).as_posix()}\n" for p in files)
    )
    _remove(final)
    new.rename(final)
    print(f"artifacts: {len(files) + 1} files in build/artifacts")


if __name__ == "__main__":
    main()
