#!/bin/sh
# Step 70: the stdlib zip (build/out/python-stdlib.zip): bytecode-only, deflated, deterministic,
# compiled by the pinned host Python. _sysconfigdata and numpy's __config__
# say nothing about the build host: make_stdlib_zip.py sets their host keys
# to fixed values, and the text rewrites below, computed from what the build knows and applied in
# this order (the triple appears only inside the build-Python's path, which goes first), replace
# the rest. Each Python distribution's METADATA rides along: a wheel's from the wheel,
# numpy's and pandas' from their pinned sdists' PKG-INFO, and beside it the top_level.txt of the
# names to import: a wheel's are what it packs, and each --metadata names its own after its `=`,
# since a tree may hold several sdists' packages. CPython's own ctypes stays out (no libffi
# in wasi-sdk); the recipe's stand-in package takes its place. The tool protocol's guest package,
# `host`, rides along as the project's own code, with `host.display` and the figures backend
# `host.figures` for a call that asks for results; the snapshot does not pre-import it.
# Each module's code is compiled under the name zipimport gives a source in the same zip, the
# archive's guest path plus the member: that path is recipes/reactor_main.c's
# STDLIB_ZIP, written there once more, and step 80's ZIP. The plot packages:
# Pillow's, kiwisolver's and matplotlib's Python files from step 55, the four pure wheels, and their
# METADATA; matplotlib's backends but the ten a plot and its saves can use, its testing and
# sphinxext folders, and every tests/ folder stay out; its mpl-data goes in as one member, an inner
# archive the runner extracts and grants at the path matplotlib computes. contourpy:
# its Python package from step 55, its _build_config.py made host-neutral as numpy's
# __config__ is, and its METADATA from the pinned sdist. lxml:
# its Python package from step 54 without isoschematron, whose stand-in takes its place,
# and its METADATA from the pinned sdist. Tier A: twenty-seven
# pure wheels, and the pure package folders of pyyaml's, markupsafe's and networkx's sdists, each
# unpacked from its pin, given its carried patches, and staged under build/pure-install/, since
# each sdist keeps an .egg-info beside the package, which the zip refuses at a tree's top; their
# METADATA is their PKG-INFO. pyyaml and markupsafe publish no pure wheel; networkx does, but a
# wheel is never patched, so a pure package that needs a carried patch comes from its sdist,
# and its entry_points.txt rides beside its METADATA (--entry-points). scipy:
# its package as step 57 installed it from meson's plan, a stand-in at scipy/odr.py
# (scipy.odr needs Fortran), its METADATA from the sdist, and its __config__.py made host-neutral
# as numpy's is. scikit-learn: its package as step 58 staged it from the
# patched sdist, its METADATA from the sdist, and its two sample photographs left out with their
# folder (`--drop`, matplotlib's rule, which applies to every input and stops when it matches
# nothing): no JPEG decoder could read them, so their loaders fail by name. seaborn and reportlab:
# seaborn's package from its sdist, which holds the licences of the code it vendors,
# staged beside tier A's, its METADATA its PKG-INFO; reportlab's wheel, without its fonts (their
# licences are not approved, and reportlab cannot read them from a zip) and, until a
# later change ships it with Tyler C. Sarna's acknowledgement, without its barcode folder, and
# without its fontfinder.py, which loads a pickle from the temporary folder and which reportlab
# removed from its source though the wheel still holds it, each by the same --drop; and one empty
# stand-in packed twice at the zip's top, as
# reportlab_mods.py and reportlab_settings.py, which reportlab imports before it would run
# ~/.reportlab_mods or ~/.reportlab_settings from the home folder as code, so it runs neither.
# statsmodels: its package as step 59 staged it from the
# patched sdist, its METADATA from the sdist, and three pure wheels, formulaic, interface-meta and
# wrapt (wrapt's own py3-none-any wheel: its C file is source and stays out); left out, each by a
# line written here so a reader sees it: the data files of the thirteen datasets whose stated
# terms the owner has not approved (each folder kept to its two modules, which
# statsmodels.datasets imports), every datasets/*/src/ folder (original sources no loader reads),
# and sandbox/rlsdata.txt, a table with no stated terms that nothing reads (`--drop` of one member
# by its exact name). python-docx and python-pptx: each package from its sdist with its carried
# patch, which reads each template through the package's loader, so it is found in the zip; their
# METADATA their PKG-INFO; and docx/templates/default-docx-template left out, the unpacked source
# of default.docx, which no module reads.
# pdfplumber: its pure wheel; pdfminer.six, which it reads PDF files with, from
# its sdist with its carried patches: one imports cryptography only where AES runs, three are
# fixes for crafted PDFs that no release has yet (a reference to itself, an image's name that leaves
# its folder, and slow ASCII85 and LZW data), and one keeps the second of those from asking the disk
# about each name many times. It goes in without its cmap folder (the predefined CJK
# character maps, read by path; a font that names one and has no ToUnicode table reads as
# `(cid:N)`); xarray from its sdist, whose licences folder holds the notices of the code it adapts,
# with its entry_points.txt, as networkx's. Both sdists' METADATA their PKG-INFO.
# drawsvg: its pure wheel, whole: its raster, video and colour helpers and its widgets folder stay,
# so each names the package it lacks (CairoSVG, imageio, pwkit, ipywidgets) as it does natively.
# cairocffi and CairoSVG, from their sdists (cairocffi's as step 56 unpacked it), staged as
# python-docx is: cairocffi's package without
# its ffi.py and its four test modules, and with recipes/cairocffi_ffi_stand_in.py as its ffi.py,
# which binds the linked _cairocffi_api (step 56) in place of loading cairo at run time; CairoSVG's
# package, with its carried patch, which reads its VERSION file through the package's loader, so it
# imports from the zip, and without its test module. Each staged folder differs from its sdist's by
# exactly those files and the stand-in, or the step stops. CairoSVG's Python source rides beside its
# bytecode (`--source`), as its licence, LGPL-3.0, asks. tinycss2, cssselect2 and imageio: their
# pure wheels.
# plotly: its two packages from its sdist with its carried patch, which reads the
# validators' table and the datasets through the package's loader, so they are found in the zip;
# its METADATA its PKG-INFO; and left out, its JupyterLab extension and the widget's script, which
# only FigureWidget in a notebook loads.
# pytz, rich with markdown-it-py, mdurl and Pygments, Faker and xyzservices: their pure wheels,
# whole (xyzservices' .data copy of its providers stays out, as every wheel's .data does; Faker's
# entry_points.txt rides along, and the judge's drivers block its pytest plugin for every family
# but Faker's). folium and branca from their sdists, staged as python-docx is: folium's package
# with its carried patch, which imports requests only where a GeoJSON URL is fetched, without its
# templates folder, three bundled scripts no Python reads (a map loads its scripts from a CDN by
# URL); branca's package with its carried patch, which reads its colour tables through the
# package's loader, so they are found in the zip, and with recipes/branca_version_stand_in.py as
# its _version.py, the module its wheel's build writes, byte for byte, so branca.__version__ is
# the release's, as folium's version check reads it.
# jsonschema, referencing and jsonschema-specifications: their pure wheels, whole (the
# metaschemas, most of them files with no suffix, ride along as data). rpds-py's compiled module
# is in the binary (step 52); its package is recipes/rpds_package_init.py staged as
# rpds/__init__.py, the file its wheels' build tool writes, which the sdist lacks, and its METADATA
# its PKG-INFO.
# segno and qrcode-artistic: their pure wheels, whole (segno's .data copy of its man page stays
# out); qrcode-artistic's entry_points.txt rides along, since segno finds its `to_pil` and
# `to_artistic` through those entry points.
# python-barcode: its pure wheel, without the two folders it would bring no reader of: its
# top-level docs folder (Sphinx's pages, which would be a package named `docs` in every guest)
# and barcode/fonts, the one font ImageWriter reads through Pillow's FreeType module, which the
# set lacks, so its PNG is drawn without text and its SVG, the default, keeps the text.
# icalendar: its pure wheel; its icalendar/tests folder, which the wheel carries, stays out as
# every package's tests do.
# holidays: from its sdist, staged as folium is, with its carried patch, which reads its
# translations' catalogues through the package's loader when its locale folder is not on disk, so
# a language named in the zip is found; its PKG-INFO is its METADATA, and its entry_points.txt
# rides beside it.
# altair: its pure wheel, without vega-themes.json, a table of chart themes no module reads; its
# Vega-Lite schema rides along as data, which it reads through its package's loader at import.
# fpdf2: from its sdist, staged as folium is, with its carried patch, which defines its HTTPS
# handler only where Python has ssl, so it imports without one; its Python source rides beside its
# bytecode (`--source`), as its licence, LGPL-3.0, asks; its sRGB colour profile rides along as
# data, read through its package's loader; its PKG-INFO is its METADATA, and its entry_points.txt
# rides beside it, as its wheel's does.
# Last, make_stdlib_zip.py writes the folder table into the zip's archive comment: each top-level
# folder's run of the directory, which a plain start reads only when a program first uses that
# folder. The snapshot reads the whole directory at build time, as before.
set -eu
. "$(dirname "$0")/common.sh"

NUMPY_SITE=$(dirname "$(find "$B/numpy-install" -type d -name numpy -path '*site-packages*' | head -n 1)")
SYSCONFIG="$W/build/lib.wasi-wasm32-$PYTHON_MM/_sysconfigdata__wasi_wasm32-wasi.py"
[ -f "$SYSCONFIG" ] || die "no WASI _sysconfigdata at $SYSCONFIG"
# traceback's reasons for the stdlib modules this platform lacks, generated beside _sysconfigdata
# by CPython's build.
MISSING_INFO="$(dirname "$SYSCONFIG")/_missing_stdlib_info.py"
[ -f "$MISSING_INFO" ] || die "no _missing_stdlib_info at $MISSING_INFO"
for pkg in pillow kiwisolver matplotlib contourpy; do
  [ -d "$B/plot-install/$pkg" ] || die "build/plot-install/$pkg is missing: run step 55"
done
[ -d "$B/lxml-install/lxml" ] || die "build/lxml-install/lxml is missing: run step 54"
[ -d "$B/regex-install/regex" ] || die "build/regex-install/regex is missing: run step 53"
[ -d "$B/scipy-install/scipy" ] || die "build/scipy-install/scipy is missing: run step 57"
[ -d "$B/sklearn-install/sklearn" ] || die "build/sklearn-install/sklearn is missing: run step 58"
[ -d "$B/statsmodels-install/statsmodels" ] || die "build/statsmodels-install/statsmodels is missing: run step 59"
[ -d "$B/cairocffi-1.7.1/cairocffi" ] || die "build/cairocffi-1.7.1 is missing: run step 56"
# pydantic-core's Python package, as its wheel lays it out: its compiled module is in the binary (step 52)
[ -f "$B/pydantic_core-2.50.4/python/pydantic_core/__init__.py" ] || die "build/pydantic_core-2.50.4 is missing: run step 52"
# rpds-py's PKG-INFO, from the tree step 52 unpacked; its compiled module is in the binary too
[ -f "$B/rpds_py-2026.9.1/PKG-INFO" ] || die "build/rpds_py-2026.9.1 is missing: run step 52"
# python-calamine's Python package, as its wheel lays it out: its compiled module is in the binary too
[ -f "$B/python_calamine-0.10.0/python/python_calamine/__init__.py" ] || die "build/python_calamine-0.10.0 is missing: run step 52"
BACKENDS="__init__.py,registry.py,_backend_pdf_ps.py,backend_mixed.py,backend_agg.py,backend_pdf.py"
BACKENDS="$BACKENDS,backend_ps.py,backend_svg.py,backend_pgf.py,backend_template.py"
# The build-Python CPython's driver built, found as scripts/python-wasi-cross finds it: its
# directory under cross-build/ is the build triple. Both are host facts the zip must not carry.
BUILD_PYTHON=""
for dir in "$CP"/cross-build/*; do
  [ "$dir" = "$W" ] && continue
  for exe in "$dir/python.exe" "$dir/python"; do
    if [ -f "$exe" ] && [ -x "$exe" ]; then BUILD_PYTHON=$exe; break 2; fi
  done
done
[ -n "$BUILD_PYTHON" ] || die "no build-Python under $CP/cross-build"
TRIPLE=$(basename "$(dirname "$BUILD_PYTHON")")
remove "$B/pyyaml-6.0.3" "$B/markupsafe-3.0.4" "$B/networkx-3.7" "$B/seaborn-0.13.2" \
  "$B/python_docx-1.2.0" "$B/python_pptx-1.0.2" "$B/pdfminer_six-20260107" "$B/xarray-2026.9.0" \
  "$B/cairosvg-2.9.1" "$B/plotly-7.1.0" "$B/folium-0.20.0" "$B/branca-0.8.2" "$B/holidays-0.109" \
  "$B/fpdf2-2.9.0" "$B/pure-install"
for sdist in pyyaml-6.0.3 markupsafe-3.0.4 networkx-3.7 seaborn-0.13.2 python_docx-1.2.0 \
  python_pptx-1.0.2 pdfminer_six-20260107 xarray-2026.9.0 cairosvg-2.9.1 \
  plotly-7.1.0 folium-0.20.0 branca-0.8.2 holidays-0.109 fpdf2-2.9.0; do
  tar -xzf "$(pinned "$sdist.tar.gz")" -C "$B"
  [ -d "$B/$sdist" ] || die "the pinned tarball did not unpack to build/$sdist"
  patch_tree "$B/$sdist"
done
mkdir -p "$B/pure-install"
cp -R "$B/pyyaml-6.0.3/lib/yaml" "$B/pure-install/yaml"
cp -R "$B/markupsafe-3.0.4/src/markupsafe" "$B/pure-install/markupsafe"
cp -R "$B/networkx-3.7/networkx" "$B/pure-install/networkx"
cp -R "$B/seaborn-0.13.2/seaborn" "$B/pure-install/seaborn"
cp -R "$B/python_docx-1.2.0/src/docx" "$B/pure-install/docx"
cp -R "$B/python_pptx-1.0.2/src/pptx" "$B/pure-install/pptx"
cp -R "$B/pdfminer_six-20260107/pdfminer" "$B/pure-install/pdfminer"
cp -R "$B/xarray-2026.9.0/xarray" "$B/pure-install/xarray"
# A package staged with files left out and stand-ins put in: each left-out file must exist in the
# sdist, and the staged folder must differ from the sdist's folder by exactly those files and the
# stand-ins (each `<name>=<recipe>`), so an upstream file renamed or added is seen here.
stage() { # sdist package folder, staged folder, "left-out files", then stand-ins
  src=$1 dst=$2 out=$3
  shift 3
  for f in $out; do
    [ -f "$src/$f" ] || die "$src has no $f to leave out"
  done
  cp -R "$src" "$dst"
  for f in $out; do rm "$dst/$f"; done
  for pair in "$@"; do
    cp "${pair#*=}" "$dst/${pair%%=*}"
  done
  # The expected difference: "- <file>" for each file left out and not put back, and the name of
  # each stand-in, whose bytes differ from the sdist's file or which the sdist lacks.
  ins=" "
  want=""
  for pair in "$@"; do
    ins="$ins${pair%%=*} "
    want="$want${pair%%=*}
"
  done
  for f in $out; do
    case "$ins" in
      *" $f "*) ;;
      *) want="$want- $f
";;
    esac
  done
  got=$(cd "$src" && find . -type f | sed 's#^\./##' | sort > "$B/.stage-src"
    cd "$dst" && find . -type f | sed 's#^\./##' | sort > "$B/.stage-dst"
    { comm -23 "$B/.stage-src" "$B/.stage-dst" | sed 's/^/- /'
      comm -13 "$B/.stage-src" "$B/.stage-dst"
      comm -12 "$B/.stage-src" "$B/.stage-dst" | while read -r f; do cmp -s "$src/$f" "$dst/$f" || echo "$f"; done; })
  rm -f "$B/.stage-src" "$B/.stage-dst"
  [ "$(printf '%s\n' "$got" | sort)" = "$(printf '%s' "$want" | sort)" ] \
    || die "build/pure-install/$(basename "$dst") differs from its sdist by: $(printf '%s ' $got), not exactly the files left out and the stand-ins"
}
stage "$B/cairocffi-1.7.1/cairocffi" "$B/pure-install/cairocffi" \
  "ffi.py test_cairo.py test_numpy.py test_pixbuf.py test_xcb.py" \
  "ffi.py=$HERE/recipes/cairocffi_ffi_stand_in.py"
stage "$B/cairosvg-2.9.1/cairosvg" "$B/pure-install/cairosvg" "test_api.py"
cp -R "$B/plotly-7.1.0/plotly" "$B/pure-install/plotly"
cp -R "$B/plotly-7.1.0/_plotly_utils" "$B/pure-install/_plotly_utils"
cp -R "$B/folium-0.20.0/folium" "$B/pure-install/folium"
stage "$B/branca-0.8.2/branca" "$B/pure-install/branca" "" \
  "_version.py=$HERE/recipes/branca_version_stand_in.py"
mkdir -p "$B/pure-install/rpds"
cp "$HERE/recipes/rpds_package_init.py" "$B/pure-install/rpds/__init__.py"
cp -R "$B/holidays-0.109/holidays" "$B/pure-install/holidays"
cp -R "$B/fpdf2-2.9.0/fpdf" "$B/pure-install/fpdf"
mkdir -p "$OUT"
host_from_source
PYTHONHASHSEED=0 "$HOSTPY" "$HERE/scripts/make_stdlib_zip.py" \
  --lib "$CP/Lib" --skip ctypes \
  --code-prefix "/usr/local/lib/python$PYTHON_TAG.zip/" \
  --tree "$NUMPY_SITE" \
  --tree "$B/pandas-install" \
  --tree "$B/plot-install/pillow" \
  --tree "$B/plot-install/kiwisolver" \
  --tree "$B/plot-install/matplotlib" \
  --tree "$B/plot-install/contourpy" \
  --tree "$B/lxml-install" \
  --tree "$B/regex-install" \
  --tree "$B/pure-install" \
  --tree "$B/scipy-install" \
  --tree "$B/sklearn-install" \
  --tree "$B/statsmodels-install" \
  --tree "$B/pydantic_core-2.50.4/python" \
  --tree "$B/python_calamine-0.10.0/python" \
  --wheel "$(pinned python_dateutil-2.9.0.post0-py2.py3-none-any.whl)" \
  --wheel "$(pinned tzdata-2026.6-py2.py3-none-any.whl)" \
  --wheel "$(pinned six-1.17.0-py2.py3-none-any.whl)" \
  --wheel "$(pinned cycler-0.12.1-py3-none-any.whl)" \
  --wheel "$(pinned pyparsing-3.3.3-py3-none-any.whl)" \
  --wheel "$(pinned packaging-26.3-py3-none-any.whl)" \
  --wheel "$(pinned fonttools-4.67.0-py3-none-any.whl)" \
  --wheel "$(pinned openpyxl-3.1.5-py2.py3-none-any.whl)" \
  --wheel "$(pinned et_xmlfile-2.0.0-py3-none-any.whl)" \
  --wheel "$(pinned xlsxwriter-3.2.9-py3-none-any.whl)" \
  --wheel "$(pinned xlrd-2.0.2-py2.py3-none-any.whl)" \
  --wheel "$(pinned pypdf-7.4.2-py3-none-any.whl)" \
  --wheel "$(pinned defusedxml-0.7.1-py2.py3-none-any.whl)" \
  --wheel "$(pinned beautifulsoup4-4.15.0-py3-none-any.whl)" \
  --wheel "$(pinned soupsieve-4.1.1-py3-none-any.whl)" \
  --wheel "$(pinned html5lib-1.1-py2.py3-none-any.whl)" \
  --wheel "$(pinned webencodings-0.6.1-py3-none-any.whl)" \
  --wheel "$(pinned tomli_w-1.2.0-py3-none-any.whl)" \
  --wheel "$(pinned jinja2-3.1.6-py3-none-any.whl)" \
  --wheel "$(pinned tabulate-0.10.0-py3-none-any.whl)" \
  --wheel "$(pinned charset_normalizer-3.5.2-py3-none-any.whl)" \
  --wheel "$(pinned xmltodict-1.0.4-py3-none-any.whl)" \
  --wheel "$(pinned sympy-1.14.0-py3-none-any.whl)" \
  --wheel "$(pinned mpmath-1.3.0-py3-none-any.whl)" \
  --wheel "$(pinned patsy-1.0.3-py2.py3-none-any.whl)" \
  --wheel "$(pinned attrs-26.1.0-py3-none-any.whl)" \
  --wheel "$(pinned more_itertools-11.2.1-py3-none-any.whl)" \
  --wheel "$(pinned toolz-1.2.0-py3-none-any.whl)" \
  --wheel "$(pinned tqdm-4.70.1-py3-none-any.whl)" \
  --wheel "$(pinned typing_extensions-4.16.0-py3-none-any.whl)" \
  --wheel "$(pinned annotated_types-0.8.0-py3-none-any.whl)" \
  --wheel "$(pinned typing_inspection-0.4.5-py3-none-any.whl)" \
  --wheel "$(pinned pydantic-2.14.3-py3-none-any.whl)" \
  --wheel "$(pinned referencing-0.37.0-py3-none-any.whl)" \
  --wheel "$(pinned jsonschema_specifications-2025.9.1-py3-none-any.whl)" \
  --wheel "$(pinned jsonschema-4.26.0-py3-none-any.whl)" \
  --wheel "$(pinned altair-6.3.0-py3-none-any.whl)" \
  --wheel "$(pinned joblib-1.6.0-py3-none-any.whl)" \
  --wheel "$(pinned cloudpickle-3.1.2-py3-none-any.whl)" \
  --wheel "$(pinned threadpoolctl-3.7.0-py3-none-any.whl)" \
  --wheel "$(pinned narwhals-2.27.1-py3-none-any.whl)" \
  --wheel "$(pinned reportlab-5.2.0-py3-none-any.whl)" \
  --wheel "$(pinned formulaic-1.2.2-py3-none-any.whl)" \
  --wheel "$(pinned interface_meta-2.0.1-py3-none-any.whl)" \
  --wheel "$(pinned wrapt-2.5.2-py3-none-any.whl)" \
  --wheel "$(pinned pdfplumber-0.11.10-py3-none-any.whl)" \
  --wheel "$(pinned drawsvg-2.4.2-py3-none-any.whl)" \
  --wheel "$(pinned tinycss2-1.5.1-py3-none-any.whl)" \
  --wheel "$(pinned cssselect2-0.10.1-py3-none-any.whl)" \
  --wheel "$(pinned imageio-2.38.1-py3-none-any.whl)" \
  --wheel "$(pinned pytz-2026.6-py2.py3-none-any.whl)" \
  --wheel "$(pinned rich-15.0.0-py3-none-any.whl)" \
  --wheel "$(pinned markdown_it_py-4.3.0-py3-none-any.whl)" \
  --wheel "$(pinned mdurl-0.1.2-py3-none-any.whl)" \
  --wheel "$(pinned pygments-2.21.0-py3-none-any.whl)" \
  --wheel "$(pinned faker-40.54.0-py3-none-any.whl)" \
  --wheel "$(pinned xyzservices-2026.9.1-py3-none-any.whl)" \
  --wheel "$(pinned segno-1.6.6-py3-none-any.whl)" \
  --wheel "$(pinned qrcode_artistic-3.0.2-py3-none-any.whl)" \
  --wheel "$(pinned python_barcode-0.16.1-py3-none-any.whl)" \
  --wheel "$(pinned icalendar-7.3.2-py3-none-any.whl)" \
  --metadata "$B/numpy-2.5.4/PKG-INFO=numpy" \
  --metadata "$B/pandas-3.1.0/PKG-INFO=pandas" \
  --metadata "$B/pillow-13.0.0/PKG-INFO=PIL" \
  --metadata "$B/kiwisolver-1.5.1/PKG-INFO=kiwisolver" \
  --metadata "$B/matplotlib-3.11.2/PKG-INFO=matplotlib,mpl_toolkits,pylab" \
  --metadata "$B/contourpy-1.4.0/PKG-INFO=contourpy" \
  --metadata "$B/lxml-6.1.3/PKG-INFO=lxml" \
  --metadata "$B/regex-2026.9.29/PKG-INFO=regex" \
  --metadata "$B/pyyaml-6.0.3/PKG-INFO=yaml" \
  --metadata "$B/markupsafe-3.0.4/PKG-INFO=markupsafe" \
  --metadata "$B/networkx-3.7/PKG-INFO=networkx" \
  --entry-points "$B/networkx-3.7/PKG-INFO" "$B/networkx-3.7/networkx.egg-info/entry_points.txt" \
  --metadata "$B/scipy-1.18.1/PKG-INFO=scipy" \
  --metadata "$B/scikit_learn-1.9.1/PKG-INFO=sklearn" \
  --metadata "$B/seaborn-0.13.2/PKG-INFO=seaborn" \
  --metadata "$B/statsmodels-0.15.0/PKG-INFO=statsmodels" \
  --metadata "$B/python_docx-1.2.0/PKG-INFO=docx" \
  --metadata "$B/python_pptx-1.0.2/PKG-INFO=pptx" \
  --metadata "$B/pdfminer_six-20260107/PKG-INFO=pdfminer" \
  --metadata "$B/xarray-2026.9.0/PKG-INFO=xarray" \
  --entry-points "$B/xarray-2026.9.0/PKG-INFO" "$B/xarray-2026.9.0/xarray.egg-info/entry_points.txt" \
  --metadata "$B/cairocffi-1.7.1/PKG-INFO=cairocffi" \
  --metadata "$B/cairosvg-2.9.1/PKG-INFO=cairosvg" \
  --source cairosvg \
  --source fpdf \
  --metadata "$B/plotly-7.1.0/PKG-INFO=plotly,_plotly_utils" \
  --metadata "$B/folium-0.20.0/PKG-INFO=folium" \
  --metadata "$B/branca-0.8.2/PKG-INFO=branca" \
  --metadata "$B/holidays-0.109/PKG-INFO=holidays" \
  --entry-points "$B/holidays-0.109/PKG-INFO" "$B/holidays-0.109/holidays.egg-info/entry_points.txt" \
  --metadata "$B/pydantic_core-2.50.4/PKG-INFO=pydantic_core" \
  --metadata "$B/rpds_py-2026.9.1/PKG-INFO=rpds" \
  --metadata "$B/fpdf2-2.9.0/PKG-INFO=fpdf" \
  --entry-points "$B/fpdf2-2.9.0/PKG-INFO" "$B/fpdf2-2.9.0/fpdf2.egg-info/entry_points.txt" \
  --metadata "$B/python_calamine-0.10.0/PKG-INFO=python_calamine" \
  --keep "matplotlib/backends=$BACKENDS" \
  --drop matplotlib/testing \
  --drop matplotlib/sphinxext \
  --drop sklearn/datasets/images \
  --drop reportlab/fonts \
  --drop reportlab/graphics/barcode \
  --drop reportlab/lib/fontfinder.py \
  --keep statsmodels/datasets/cancer=__init__.py,data.py \
  --keep statsmodels/datasets/ccard=__init__.py,data.py \
  --keep statsmodels/datasets/china_smoking=__init__.py,data.py \
  --keep statsmodels/datasets/committee=__init__.py,data.py \
  --keep statsmodels/datasets/copper=__init__.py,data.py \
  --keep statsmodels/datasets/cpunish=__init__.py,data.py \
  --keep statsmodels/datasets/fair=__init__.py,data.py \
  --keep statsmodels/datasets/fertility=__init__.py,data.py \
  --keep statsmodels/datasets/heart=__init__.py,data.py \
  --keep statsmodels/datasets/interest_inflation=__init__.py,data.py \
  --keep statsmodels/datasets/scotland=__init__.py,data.py \
  --keep statsmodels/datasets/spector=__init__.py,data.py \
  --keep statsmodels/datasets/star98=__init__.py,data.py \
  --drop statsmodels/datasets/anes96/src \
  --drop statsmodels/datasets/co2/src \
  --drop statsmodels/datasets/elnino/src \
  --drop statsmodels/datasets/grunfeld/src \
  --drop statsmodels/datasets/macrodata/src \
  --drop statsmodels/datasets/modechoice/src \
  --drop statsmodels/datasets/randhie/src \
  --drop statsmodels/datasets/sunspots/src \
  --drop statsmodels/sandbox/rlsdata.txt \
  --drop docx/templates/default-docx-template \
  --drop pdfminer/cmap \
  --drop plotly/labextension \
  --drop plotly/package_data/widgetbundle.js \
  --drop folium/templates \
  --drop docs \
  --drop barcode/fonts \
  --drop altair/vegalite/v6/schema/vega-themes.json \
  --inner matplotlib/mpl-data \
  --file "$SYSCONFIG=_sysconfigdata__wasi_wasm32-wasi.py" \
  --file "$MISSING_INFO=_missing_stdlib_info.py" \
  --file "$HERE/recipes/ctypes_stand_in/__init__.py=ctypes/__init__.py" \
  --file "$HERE/recipes/ctypes_stand_in/_types.py=ctypes/_types.py" \
  --file "$HERE/recipes/ctypes_stand_in/util.py=ctypes/util.py" \
  --file "$HERE/recipes/mmap_stub.py=mmap.py" \
  --file "$HERE/recipes/lxml_isoschematron_stand_in.py=lxml/isoschematron.py" \
  --file "$HERE/recipes/scipy_odr_stand_in.py=scipy/odr.py" \
  --file "$HERE/recipes/reportlab_start_up_stand_in.py=reportlab_mods.py" \
  --file "$HERE/recipes/reportlab_start_up_stand_in.py=reportlab_settings.py" \
  --file "$HERE/recipes/guest/host/__init__.py=host/__init__.py" \
  --file "$HERE/recipes/guest/host/_calls.py=host/_calls.py" \
  --file "$HERE/recipes/guest/host/tools.py=host/tools.py" \
  --file "$HERE/recipes/guest/host/display.py=host/display.py" \
  --file "$HERE/recipes/guest/host/figures.py=host/figures.py" \
  --replace "cross-build/$TRIPLE/$(basename "$BUILD_PYTHON")=cross-build/build/python" \
  --replace "$WASI_SDK_DIR=wasi-sdk" \
  --replace "$WASMTIME_DIR=wasmtime" \
  --replace "$TRIPLE=build" \
  --replace "$HERE=/wasi-python-build" \
  "$OUT/python-stdlib.zip"
