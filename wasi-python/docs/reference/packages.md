# Packages

This page lists the packages in the artifact set, with their versions and a line on what works. The [limitations page](limitations.md) has what does not.

Every package here is pinned to one version. The set carries one version of each package, built from its released source, not a choice of versions. Compiled code is linked into `python.wasm` as *builtin modules*: modules compiled into the interpreter itself, so nothing is loaded from a shared library at run time. The Python half of each package is in the stdlib zip.

## The interpreter

CPython 3.15.2, built for `wasm32-wasip1`. `python.wasm -V` prints the version, then a line of the platform's facts:

> (wasm32-wasip1: numpy's default integer is 32-bit; no threads; no ctypes, mmap, sockets, ssl or scipy.odr; compute about 1.3 to 2.3 times slower than native)

`zlib`, `bz2`, `lzma`, `compression.zstd` and `sqlite3` are built in, over zlib, bzip2 1.0.8, liblzma from xz 5.8.4, libzstd 1.5.7 and SQLite 3.54.1. `bz2`, `lzma`, `compression.zstd` and `tarfile`'s `bz2`, `xz` and `zst` modes write the same bytes as native Python. `zipfile`'s `ZIP_ZSTANDARD`, `shutil`'s `zstdtar` format and pandas' `compression="zstd"` work. `sqlite3` has native's feature set: FTS3/4/5, R-tree, Geopoly, math functions, dbstat and percentile.

## Compiled packages

| package | version | what works |
|---|---|---|
| numpy | 2.5.4 | Built in. Linear algebra, `dot` and `matmul` run on the set's OpenBLAS 0.3.34, as native numpy's do. The default integer is 32-bit. |
| pandas | 3.1.0 | Built in, including `read_html`, `read_xml` and `to_xml` through lxml, `.xlsx` through openpyxl and xlsxwriter, and the Styler. |
| scipy | 1.18.1 | Everything but `scipy.odr`: `linalg`, `sparse`, `optimize` (HiGHS's `linprog` and `milp`), `integrate`, `interpolate`, `signal`, `fft`, `special`, `stats`, `spatial`, `ndimage`, `cluster`, `io` and the rest. It runs on one thread. |
| scikit-learn | 1.9.1 | Every public submodule, and its six bundled datasets. It runs serially, with the same answers. |
| statsmodels | 0.15.0 | Every public submodule, `statsmodels.api` and `statsmodels.formula.api` included, with formulaic 1.2.2 (with interface-meta 2.0.1 and wrapt 2.5.2) as a second formula engine. Sixteen public-domain datasets ship. |
| matplotlib | 3.11.2 | The Agg backend. PNG, JPEG, PDF, PS, EPS and SVG save. Contours through contourpy 1.4.0, and Delaunay triangulations through qhull 8.0.2. Text through FreeType 2.14.3, HarfBuzz 14.1.0, SheenBidi 3.0.0 and libraqm 0.10.5. See [matplotlib](../how-to/matplotlib.md). |
| Pillow | 13.0.0 | Its core, with zlib and libjpeg-turbo 3.2.0: PNG and JPEG (and MPO) read and write; WebP, TIFF's compressions and JPEG 2000 do not. This software is based in part on the work of the Independent JPEG Group. |
| kiwisolver | 1.5.1 | Built in, as one of matplotlib's dependencies. |
| contourpy | 1.4.0 | Contours for matplotlib. Its threaded algorithm runs on one thread. |
| lxml | 6.1.3 | `lxml.etree` and `lxml.objectify` over libxml2 2.15.4 and libxslt 1.1.45 with libexslt: XPath, XSLT, XInclude, C14N, DTD, XML Schema, RELAX NG and Schematron validation, the HTML parser and `iterparse`. |
| regex | 2026.9.29 | Fuzzy matching, full Unicode properties, graphemes, variable-length lookbehind, `captures()`, with native regex's answers. |
| cairocffi | 1.7.1 | Built in, over cairo 1.18.6 with pixman 0.46.4 and libpng 1.6.59, and cffi 2.1.1's C backend: image, PDF and SVG surfaces, PNG in and out, text in matplotlib's DejaVu fonts. No PostScript. |
| HTML and XML | beautifulsoup4 4.15.0, soupsieve 4.1.1 | parse messy HTML, CSS selectors |
| pydantic-core | 2.50.4 | Built in, compiled from Rust: the core of pydantic 2.14.3, which the zip carries with annotated-types and typing-inspection; validation, serialization, JSON and JSON Schema, with native pydantic's results. A recursive model nests at most 49 levels. |
| rpds-py | 2026.9.1 | Built in, compiled from Rust: the persistent maps, sets, lists and queues under jsonschema 4.26.0, which the zip carries with referencing and jsonschema-specifications; validation against every draft's schema, with native jsonschema's results. |
| python-calamine | 0.10.0 | Built in, compiled from Rust: reads `.xlsx`, `.xlsm`, `.xlsb`, `.xls` and `.ods` from a path, a file or bytes, alone or as pandas' `engine="calamine"`, with native python-calamine's results. It only reads. |

A *golden job* is a fixed program whose output the project compares with native Python's at the same pins. numpy, pandas, scipy, scikit-learn, statsmodels, matplotlib, Pillow, lxml, regex, pydantic, jsonschema and python-calamine each have golden jobs, and each gives native's answers.

`_rust_probe` is a builtin module too: the build's own checks use it to panic on purpose and to test Rust's entropy. It is not an API; do not import it.

## Pure-Python packages

matplotlib brings fontTools 4.67.0, cycler, pyparsing and packaging. The zip also carries python-dateutil, tzdata and six. Besides these, the stdlib zip carries thirty pure-Python packages, plus pydantic with annotated-types and typing-inspection, jsonschema with referencing and jsonschema-specifications, seaborn, reportlab, python-docx, python-pptx, pdfplumber with pdfminer.six, xarray, drawsvg, CairoSVG with tinycss2 and cssselect2, imageio, plotly, pytz, rich with markdown-it-py, mdurl and Pygments, Faker, folium with branca and xyzservices, segno with qrcode-artistic, python-barcode, icalendar, holidays, altair, and fpdf2:

| family | distribution and version | what it is for |
|---|---|---|
| Excel | openpyxl 3.1.5, et-xmlfile 2.0.0 | read and write `.xlsx`; pandas' `.xlsx` reader |
| | xlsxwriter 3.2.9 | write `.xlsx` (pandas' default writer), in memory too |
| | xlrd 2.0.2 | read old `.xls` files |
| plotting | seaborn 0.13.2 (beside matplotlib) | statistical plots over pandas frames |
| | plotly 7.1.0 | interactive figures: JSON, and HTML pages with plotly.js inside or from its CDN |
| | altair 6.3.0 | interactive Vega-Lite charts: JSON, and HTML pages that load Vega from its CDN |
| maps | folium 0.20.0, branca 0.8.2 | Leaflet maps as HTML pages: markers, GeoJSON, choropleths, colour scales |
| | xyzservices 2026.9.1 | tile providers' URLs and attributions |
| drawing | drawsvg 2.4.2 | vector drawings and SMIL animations, saved as SVG, HTML, PNG or GIF |
| | CairoSVG 2.9.1, tinycss2 1.5.1, cssselect2 0.10.1 | any SVG to PNG, PDF or SVG, drawn by cairo through cairocffi |
| | imageio 2.38.1 | images and animated GIFs through Pillow |
| labelled arrays | xarray 2026.9.0 | n-dimensional arrays with named dimensions and labels; netCDF3 through scipy |
| PDF | pypdf 6.21.4 | read, extract text, merge, split, encrypt (RC4) |
| | reportlab 5.0.1 | write PDFs: text, tables, charts, Unicode text, images |
| | fpdf2 2.9.0 | write PDFs from text, tables, images, SVG and simple HTML; LGPL-3.0, its source in the zip |
| | pdfplumber 0.11.10, pdfminer.six 20260107 | text, words with their positions, and tables from PDF pages |
| documents | python-docx 1.2.0 | read and write Word `.docx` |
| | python-pptx 1.0.2 | read and write PowerPoint `.pptx`, charts included |
| office | segno 1.6.6, qrcode-artistic 3.0.2 | QR and Micro QR codes as SVG, PNG, EPS, PDF and text; Wi-Fi, vCard and payment codes; Pillow images and codes over a picture. See [QR codes and barcodes](../how-to/qr-codes-and-barcodes.md) |
| | python-barcode 0.16.1 | EAN, UPC, ISBN, Code 39, Code 128, GS1-128 and more, as SVG, or PNG without its text |
| | icalendar 7.3.2 | read and write `.ics` calendars: events, to-dos, alarms, time zones |
| | holidays 0.109 | public and market holidays of about 250 countries and markets, in their languages |
| HTML and XML | beautifulsoup4 4.15.0, soupsieve 4.1.1 | parse messy HTML, CSS selectors |
| | html5lib 1.1, webencodings 0.6.1 | a browser's HTML parsing; bs4's `html5lib` parser |
| | defusedxml 0.7.1 | parse untrusted XML, refusing entity tricks |
| | xmltodict 1.0.4 | XML to dicts and back |
| text formats | pyyaml 6.0.3 | YAML |
| terminal text | rich 15.0.0, markdown-it-py 4.3.0, mdurl 0.1.2 | tables, panels, trees, Markdown and pretty values, as text, HTML or SVG |
| | Pygments 2.21.0 | syntax highlighting as HTML, terminal text and more |
| | tomli-w 1.2.0 | write TOML (the stdlib's `tomllib` reads it) |
| | jinja2 3.1.6, markupsafe 3.0.4 | templates, HTML escaping |
| | tabulate 0.10.0 | text tables; `df.to_markdown()` |
| | charset-normalizer 3.5.2 | guess a file's encoding |
| modelling | networkx 3.7 | graphs and their algorithms |
| | patsy 1.0.3 | model formulas (`y ~ x + C(g)`) to design matrices |
| symbolic | sympy 1.14.0, mpmath 1.3.0 | symbolic maths; arbitrary precision |
| time zones | pytz 2026.6 | the tz database's zones, `localize` and `normalize`; pandas takes its zones |
| test data | Faker 40.54.0 | fake names, addresses, e-mails and more, in 110 locales |
| validation | pydantic 2.14.3, annotated-types 0.8.0, typing-inspection 0.4.5 | typed models: validation, serialization and JSON Schema, over the compiled pydantic-core |
| | jsonschema 4.26.0, referencing 0.37.0, jsonschema-specifications 2025.9.1 | validate JSON documents against a schema of any draft, over the compiled rpds-py |
| utilities | attrs 26.1.0, typing-extensions 4.16.0 | classes without boilerplate; typing backports |
| | more-itertools 11.2.1, toolz 1.2.0 | iteration and functional helpers |
| | tqdm 4.70.1 | progress bars |
| | joblib 1.6.0, cloudpickle 3.1.2 | caching, `Parallel`, pickling closures |
| | threadpoolctl 3.7.0 | thread-pool limits (there are none to limit here) |
| | narwhals 2.27.1 | dataframe-agnostic code over pandas |

pyyaml and markupsafe come from their source releases and run as pure Python: pyyaml has no libyaml, and `yaml.CSafeLoader` is absent. Each package's `importlib.metadata` answers work, so `df.to_markdown()` finds tabulate.

python-docx and python-pptx start from their own default templates, which they read from the zip. python-pptx's `fit_text()` needs Pillow's FreeType module, which the set lacks: it raises `OSError` looking for the system's fonts, or `ImportError` when given `font_file=`. Set a font size instead.

Each family has a golden job whose output equals native Python's at the same pins. drawsvg ships no tests of its own, so the project checks it instead: its golden job shows the guest writes native drawsvg's SVG and HTML bytes, the SVG-to-PNG job its PNGs and GIFs pixel for pixel, and a second check shows what the set lacks raises by name.

## What is not carried

These are not in the set, so each raises its `ImportError`, as it does natively without it:

- `requests`, for folium's `GeoJson` given a URL (the guest has no network either);
- `cryptography`, which pypdf, pdfminer.six and fpdf2 need for AES;
- `vl-convert-python`, for altair's PNG, SVG and PDF output and its inline HTML;
- `uharfbuzz`, for fpdf2's text shaping;
- `pypdfium2`, for pdfplumber's page images;
- `kaleido`, for plotly's static images, and `anywidget`, for its `FigureWidget`;
- `antlr4` and `lark`, for sympy's `parse_latex`;
- `odfpy`, for pandas' `engine="odf"`, and `pyxlsb`, for `.xlsb` files;
- `cssselect` and `lxml_html_clean`, for `lxml.cssselect` and `lxml.html.clean`;
- `imageio-ffmpeg`, for drawsvg's and imageio's video output;
- `pwkit`, for `drawsvg.color`, and `ipywidgets`, for `drawsvg.widgets`.

pdfplumber's `page.to_image()` needs pypdfium2, which is not carried; it raises `ModuleNotFoundError`. pdfminer.six reads files encrypted with RC4, and raises `ModuleNotFoundError` naming `cryptography` for one encrypted with AES. xarray's other file engines (netCDF4, h5netcdf, zarr) and its tutorial data are not carried; netCDF3 works through scipy, a file by path with `open_dataset(path, mmap=False)`.

plotly writes a figure's JSON and HTML: `write_html(..., include_plotlyjs=True)` makes a page that works offline, and `include_plotlyjs="cdn"` one that loads plotly.js from plotly's CDN. Static images (`to_image`, `write_image`) need kaleido, which drives a Chrome browser and cannot run here; they raise. `FigureWidget` needs anywidget and a notebook, and raises `ImportError`.

rich writes plain text when nothing is a terminal, as it does natively when piped. Its live displays refresh themselves from a thread, which the guest cannot start: `track`, `Progress()` and `Console.status()` raise `RuntimeError`. `Progress(auto_refresh=False)` works; call `refresh()` yourself.

folium writes a map's HTML page, which loads Leaflet, jQuery and Bootstrap from their CDNs when a browser opens it, as it does natively. A `GeoJson` given a URL raises `ModuleNotFoundError` naming `requests`; give it a dict or a file instead.

altair writes a chart's JSON and HTML. The HTML page loads Vega, Vega-Lite and vega-embed from their CDN when a browser opens it, as it does natively. Saving to PNG, SVG or PDF raises `ValueError`, and `to_html(inline=True)` raises `ImportError`; both name vl-convert-python. `Chart.show()` needs IPython, or a browser with the browser renderer, and `altair.datasets` needs the network. altair reads `HOME` while it is imported; the runner always sets one, and an engine of your own must too. For a static image, draw it with matplotlib.

fpdf2 writes PDFs in memory: `bytes(pdf.output())`. The fourteen core fonts need no file and cover Latin-1; for other text, add DejaVu Sans from `matplotlib.get_data_path()`. Text shaping raises `FPDFException` naming uharfbuzz, and AES encryption `OSError` naming cryptography; RC4 encryption works. An image given by URL fails, since the guest has no network and no `ssl`.

reportlab's bitmap renderer needs rlPyCairo, which is not carried either; it raises `RenderPMError`. Draw reportlab charts to PDF or SVG instead.

CairoSVG and cairocffi draw through cairo, which is built in. Text is drawn in matplotlib's DejaVu fonts: serif families in DejaVu Serif, monospace ones in DejaVu Sans Mono, and every other family in DejaVu Sans. imageio writes GIFs and reads and writes the formats Pillow knows; its plugins that need a program or a compiled package it does not carry (ffmpeg, PyAV, FreeImage, OpenCV, GDAL and others) raise when used.

## Adding a package of your own

You cannot add a compiled package: the guest has no `dlopen` and loads no shared library. A pure-Python package can come from a read-only grant named in `import_path=`, as on the [guest filesystem](guest-filesystem.md#the-import-path) page. It comes after the runtime on the import path, so a module the set already has is the set's, unless the program moves that folder ahead of the zip on `sys.path` before the module's first import.

There is no `pip` inside the guest.

fpdf2 and CairoSVG are LGPL-3.0, so each ships with its source beside its bytecode in the zip, and a program can use a modified copy instead. Grant a folder holding it with `import_path=`, and move that folder ahead of the zip on `sys.path` before the first import. A package snapshot imports the package while it is made, so leave it out with `packages=`. The licence notices are in `LICENSES/fpdf2.txt` and `LICENSES/cairosvg.txt`.

To build a package into the artifact set itself, see [Adding a package](../contributing/adding-a-package.md).

## Tell an agent what it can import

`wasi_python.packages()` lists each Python package in the runtime with its version and the names to import. It reads the stdlib zip and starts no guest. `str()` of one is a line for a prompt:

```python
from wasi_python import packages

prompt = "Python packages you can import:\n" + "\n".join(map(str, packages()))
```

```
Python packages you can import:
attrs 26.1.0 (import attr, attrs)
beautifulsoup4 4.15.0 (import bs4)
...
scikit-learn 1.9.1 (import sklearn)
...
```

The command `wasi-python packages` prints the same lines, and `wasi-python packages --json` prints them as one JSON line. See [Command line](cli.md#list-the-packages).

The list is the runtime's. A package a grant adds through `import_path=` is not in it. The C libraries and the interpreter's own modules are not listed either.

`make_package_snapshot(packages=...)` takes names, not `Package` objects: pass `[p.name for p in packages()]`.

## In one line

CPython 3.15.2 with numpy, pandas, scipy, scikit-learn, statsmodels, matplotlib, lxml, regex, pydantic-core, rpds-py and python-calamine compiled in, and thirty pure-Python packages plus pydantic, jsonschema, seaborn, reportlab, python-docx, python-pptx, pdfplumber with pdfminer.six, xarray, drawsvg, CairoSVG, imageio, plotly, altair and fpdf2 in the zip, each at one pinned version.
