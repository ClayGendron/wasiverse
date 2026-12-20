# Limitations

What does not work in the guest, or works differently from native Python, and why. Most of it follows from the platform: `wasm32-wasip1` is a 32-bit machine with WASI's system interface, which has no threads, no processes, no network and no shared libraries. The project documents these facts rather than patching them away. Each fact below has its reason beside it.

A known failure in a package's own test suite, or in one of the project's checks, points at a section of this page.

## The platform's facts

`python.wasm -V` prints them after its version:

> (wasm32-wasip1: numpy's default integer is 32-bit; no threads; no ctypes, mmap, sockets, ssl or scipy.odr; compute about 1.3 to 2.3 times slower than native)

- **numpy's default integer is 32-bit.** `wasm32`'s C `long` is 32 bits, and numpy's default integer follows it. So `np.arange(1_000_000).sum()` wraps; pass `dtype=np.int64`.
- **No threads.** `wasm32-wasip1` has no threads. Code that starts one fails, and nothing runs in parallel inside the guest.
- **No processes.** WASI has no `fork` or `exec`, so `subprocess` and `multiprocessing` cannot start anything.
- **No network.** The guest has no sockets. Data comes in through a grant, a mount, standard input or a host tool.
- **No `_ctypes`.** WASI has no `dlopen`, so no library can be loaded. `import ctypes` works: it sizes wasm32's C types and gives numpy their dtypes, but loading a library or calling through a pointer raises `OSError`.
- **No `mmap`.** WASI cannot map a file into memory. A memory map (joblib's `mmap_mode`, for one) raises `OSError`, and Pillow falls back to reading the file, silently. pandas' parallel `read_csv`, chosen by setting `mode.max_threads` above 1, maps its file and raises `OSError`; leave the option unset.
- **No `_ssl`.** There is no network for TLS to protect.
- **`compression.zstd` runs on one thread, without legacy frames.** A compressor given `nb_workers` above 0 raises `ValueError`, and frames written by zstd before 0.8 (2016) do not decode.
- **No `scipy.odr`.** It needs ODRPACK, which is Fortran, and scipy has deprecated it for removal. `import scipy.odr` raises `ImportError` saying so.
- **No `dup`.** WASI cannot duplicate a descriptor. `os.dup`, `os.dup2` and `os.pipe2` exist and raise `OSError` (`ENOTSUP`); `os.pipe` is absent. `ndarray.tofile` and `np.fromfile` on real files fail for the same reason; use `tobytes()` and `np.frombuffer`, or `io.BytesIO`. `np.save` and `np.load` of paths and open files work.
- **No `resource` module.** WASI has no `getrusage` or `setrlimit`, so `import resource` raises `ModuleNotFoundError`.
- **No floating-point status flags.** WebAssembly arithmetic sets none, so what only the hardware signals stays silent: `np.array([1.0]) / 0`, `np.log(0.0)` and `np.sqrt(-1.0)` give native's values with no `RuntimeWarning`, and `np.errstate(all="raise")` does not raise for them. Check with `numpy.isfinite` where it matters. numpy's own software signals (integer division by zero, float16 overflow) warn and raise as natively.
- **No `/dev/null` and no permission bits.** `os.devnull` names a path that does not exist. `os.chmod` succeeds and changes nothing, and `st_mode` carries no permission bits.
- **Errors are WASI's numbers.** A missing path is `[Errno 44]` (`ENOENT`), where Linux says `[Errno 2]`. Under a read-only grant, removing a path raises `PermissionError` even when the path does not exist.
- **At most 4 GiB of memory.** wasm32 addresses 65,536 pages of 64 KiB. A request past that, or past the runner's `memory_bytes` limit, raises `MemoryError`. Linear algebra needs about 16 MiB more than the program holds: OpenBLAS maps a buffer at its first call, and if the limit leaves no room it ends the call with exit status 1 instead of raising.
- **Deep recursion stops earlier than native.** Recursion through Python code raises `RecursionError` after 40 to 250 levels, where native Python allows 1,000, because the guest's C stack is small. Recursion in C over nested data (`repr`, `==`, `hash`, `json` of deeply nested structures) raises too. A few deeper cases end the call with the trap "stack overflow", such as freeing a list nested more than about 32,000 deep. A trap ends only that call.
- **A Rust panic.** A panic inside a PyO3 function, in pydantic-core, rpds-py or another Rust module, raises `pyo3_runtime.PanicException`, which a program can catch, and the run goes on.
- **A recursive pydantic model nests at most 49 levels.** pydantic-core's recursion guard stops at 49 levels on every wasm build, where native stops at 255: validating deeper data raises a `ValidationError` (`recursion_depth_exceeded`), and dumping it raises `ValueError`.
- **`.xlsb` and `.ods` read through calamine only.** pandas' own engines for them need pyxlsb and odfpy, which the set does not carry, so `engine="pyxlsb"` and `engine="odf"` raise `ImportError`. Read them with `engine="calamine"`, or with python-calamine alone. Nothing in the set writes them. See [Excel, PDF and XML](../how-to/excel-pdf-xml.md).
- **No `EmailStr`.** Email validation needs email-validator, which the set does not carry, so a model with an `EmailStr` or `NameEmail` field raises `ImportError` when it is defined.
- **pydantic's and jsonschema's hash keys are fixed in a prepared image.** pydantic-core's Rust hash maps, and rpds-py's under jsonschema, draw their keys once, at first use. An image whose prelude imports pydantic, as `make_package_snapshot()` does by default, may keep keys it drew then, and one whose prelude builds a model or imports jsonschema, which builds its registry of metaschemas over rpds-py's maps, does, the same in every image of the set; see the [security model](../explanation/security-model.md#time-randomness-and-hashing).
- **`decimal` is the pure-Python module.** The guest has no `_decimal`, CPython's C accelerator, so `decimal` is `_pydecimal`, whose exponents are unbounded: `Decimal((0, (1,), 10**30))` builds a value where native raises `OverflowError`, and pydantic accepts it as a decimal.
- **Builtin modules have no `__file__`.** The packages' compiled modules (numpy's, `lxml.etree`, `PIL._imaging`) are linked in, so code that reads their `__file__` fails.
- **Compute is slower than native.** numpy's own loops have no SIMD, and nothing runs on a second core; expect about 1.3 to 2.3 times native's time for numeric work.

## SQLite

`sqlite3` has native's feature set (FTS3/4/5, R-tree, Geopoly, math functions). WASI has no file locks, so SQLite uses its WASI default, a lock directory, and these facts follow from it:

- One connection holds the database, through a `<db>.lock` directory beside it, while it writes or has a statement open. A second connection then gets "database is locked" after its busy timeout.
- `journal_mode=wal` stays `delete`, unless the connection first sets `locking_mode=exclusive`.
- A guest stopped inside a transaction leaves `<db>.lock` and a hot journal. In a reused root, remove the lock directory and SQLite rolls the journal back. A call with `root=True` never sees a stale lock, since its root is fresh.
- A database in a read-only folder opens only through a URI that takes no lock, such as `file:<path>?immutable=1` with `uri=True`, because the lock is a directory made beside it.
- SQLite's own randomness (`random()`, temporary file names) is seeded from the time in whole seconds, since the guest has no `/dev/urandom`. Use `secrets`, `uuid.uuid4()` or `os.urandom` for identifiers.
- SQLite's math functions follow the guest's C library, so their last digits can differ from native's.
- No `load_extension`, since WASI has no `dlopen`. `sqlite3.threadsafety` is 0.
- sqlite3 over a mount is not supported: it needs ranged writes and locking.

## Packages that are not in the set

The set is fixed at build time. See [Packages](packages.md) for what it carries.

- **No `pip` in the guest.** Packages are compiled in or carried in the read-only stdlib zip; nothing is installed at run time. Pure-Python code of your own can be imported from a read-only grant through `import_path=`.
- **No pyarrow**, so no Parquet. CSV, JSON, Excel and pickle work.
- **No cryptography and no pypdfium2.** pypdf and pdfminer.six read files encrypted with RC4, and raise for one encrypted with AES. pdfplumber reads text and tables, but `page.to_image()` raises `ModuleNotFoundError`.
- **No predefined CJK character maps in pdfminer.six.** A font that names one of Adobe's CJK maps and has no ToUnicode table reads as `(cid:N)`. Most files carry a ToUnicode table and read normally.
- **rich's live displays need a thread.** `track`, `Progress()` and `Console.status()` refresh themselves from a thread, which the guest cannot start, so they raise `RuntimeError`. `Progress(auto_refresh=False)` works: call `refresh()` yourself.
- **jsonschema checks some formats, not all.** A `FormatChecker` checks email addresses, IP addresses, dates, regular expressions and UUIDs. The formats whose checkers need jsonschema's `format` extras (host names, URIs, `date-time`, durations, JSON pointers, colours) pass unchecked, as natively without those extras.
- **jsonschema fetches no remote `$ref`.** A schema that refers to another by an `http` or `https` address raises, since the guest has no network. Put the schemas it refers to in a `referencing.Registry`.
- **folium fetches nothing.** A `GeoJson` given a URL raises `ModuleNotFoundError` naming `requests`, which the set lacks, and the guest has no network either; give it a dict or a file. A map's page loads Leaflet and its plugins from their CDNs when a browser opens it, as natively.
- **No static images from plotly.** `fig.to_image()` and `fig.write_image()` need kaleido, which runs a Chrome browser in another process; the guest has neither processes nor a browser, so they raise. `fig.to_json()` and `fig.write_html()` work, and an HTML page can carry plotly.js itself (`include_plotlyjs=True`). For a static image, use matplotlib. `FigureWidget` needs anywidget and `iplot` an IPython notebook, `create_ternary_contour` needs scikit-image, and plotly's polars and pyarrow frames need those packages; none is carried, and each raises `ImportError`.
- **No static images from altair.** Saving a chart to PNG, SVG or PDF, and `to_html(inline=True)`, need vl-convert-python, a compiled package with a JavaScript engine, which is not carried; they raise naming it. `to_json()`, `to_html()` and `save()` to `.html` or `.json` work, and the page loads Vega from its CDN when a browser opens it. `Chart.show()` needs IPython with the default renderer, or a browser with the browser renderer; neither is here, so it raises. `altair.datasets` fetches every dataset over the network, so it raises too. For a static image, use matplotlib.
- **altair reads `HOME` while it is imported.** Without `HOME`, `import altair` raises `RuntimeError`. The runner always sets one. An engine of your own must set it too.
- **fpdf2 shapes no text and encrypts with RC4 only.** Text shaping needs uharfbuzz and raises `FPDFException`; AES encryption and signing need cryptography, and AES raises `OSError` naming it. RC4 encryption works. An image given by URL fails, since the guest has no network and no `ssl`; give a file, bytes or a Pillow image.
- **No netCDF4, h5netcdf or zarr for xarray.** `to_netcdf()` and `open_dataset()` read and write netCDF3 through scipy; the other engines and `xarray.tutorial` raise as natively without their packages. scipy maps a netCDF3 file opened by path, and the guest has no `mmap`, so `open_dataset(path)` raises `OSError`: pass `mmap=False`, or an open file.
- **drawsvg draws PNG and GIF, but no video.** `rasterize`, `save_png` and `save_gif` work through CairoSVG and imageio; `save_mp4` needs ffmpeg, a program the guest cannot run. `drawsvg.color` needs pwkit, which is not carried, and raises `ImportError`. `embed_google_font` raises `URLError: unknown url type: https`: the guest has no `ssl` module, so no HTTPS, and no network. `drawsvg.widgets` raises `ModuleNotFoundError` naming `ipywidgets`.
- **No MP4 or other video.** imageio writes video through ffmpeg, a program the guest cannot run, and its plugins that need a compiled package the set does not carry (PyAV, FreeImage, OpenCV, GDAL, astropy and others) raise when used. GIFs and every format Pillow knows work.
- **No PostScript from cairo.** cairo's PostScript surface needs a temporary file, which the guest cannot make, so `cairocffi.PSSurface` and CairoSVG's `svg2ps` raise `OSError`. PNG, PDF and SVG work.
- **cairo's text uses DejaVu only, with no shaping.** cairo is built without fontconfig. A family name selects DejaVu Serif, DejaVu Sans Mono or DejaVu Sans; CairoSVG reads only the first family of a list, so `"Inconsolata, monospace"` draws in DejaVu Sans. Arabic and Indic scripts are not shaped. A family beginning `@cairo:`, and an explicit `ToyFontFace`, draw in cairo's built-in stroke font, and after `select_font_face` the context's `get_font_face()` is a `FontFace`, not a `ToyFontFace`.
- **cairocffi's callbacks are a fixed pool.** At most 128 stream surfaces, and 128 image surfaces over a buffer, are alive at once; the next raises `MemoryError`. `ImageSurface` takes its buffer as an `array.array`: a `bytearray` or numpy array needs `ctypes`, which cannot give an address here. cffi itself is not carried, only the C backend cairocffi runs on, and neither is gdk-pixbuf, so `cairocffi.pixbuf` raises `OSError`.
- **drawsvg's `as_gif()` with no file needs a temporary file.** Pass a path in a writable grant, or an `io.BytesIO`.
- **No `cssselect` and no `lxml_html_clean`**, so `lxml.cssselect` and `lxml.html.clean` raise lxml's own `ImportError`, as natively without them.
- **No SQLite extensions** (`load_extension`), as above.
- **Pillow has zlib and libjpeg-turbo, and none of its other codec libraries.** PNG and JPEG work, as do the formats Pillow reads itself, such as GIF, BMP and uncompressed TIFF. WebP, AVIF, JPEG 2000 and TIFF's compressions raise an error.
- **python-barcode draws no text on a PNG.** Its `ImageWriter` draws the digits through Pillow's FreeType module, which the set's Pillow lacks, so a PNG with text raises `ImportError`. Pass `writer_options={"write_text": False}`, or draw the SVG, the default, which keeps its text, and turn it into a PNG with CairoSVG.
- **dateutil's `gettz` reads its own zones.** The guest has no system zone folder, so `dateutil.tz.gettz` reads the zone tarball python-dateutil ships, tzdata 2024a. A linked zone takes its target's name there, so `gettz("Arctic/Longyearbyen")` is named `Atlantic/Jan_Mayen`. `zoneinfo.ZoneInfo` reads the set's own tzdata, which is newer.
- **icalendar's `example()` raises.** `Calendar.example()` and its kin read sample `.ics` files from icalendar's tests folder, which the set does not ship. Read your own file with `Calendar.from_ical` instead.
- **holidays names each country's holidays in that country's language.** The guest sets no locale variable, so `holidays.DE()` says "Neujahr". Pass `language="en_US"`, or pass `LANGUAGE` or `LANG` in the call's `env=`.
- **No C extension of your own.** A compiled module must be linked into `python.wasm` when it is built; the guest cannot load one.

## On Windows

A writable grant answers as Windows does; a mount answers the same on every host.

- `os.rename` of a folder onto a file replaces the file on a Windows grant. A mount never does, and answers `ENOTDIR`, as a Linux or macOS grant does.
- A Windows grant cannot remove or rename a file the guest holds open, so `tempfile.TemporaryFile` and an `os.replace` inside a `NamedTemporaryFile`'s `with` fail there. A mount allows both.
- A mount refuses a name with a backslash or a colon with `EINVAL` on every host, so a guest cannot name a file such as `12:30.csv` on a mount, where it can on a Linux or macOS grant.
- A Windows grant cannot make a name with a colon, and opening a folder for reading there gives `OSError` `EINVAL` where other hosts give `IsADirectoryError`.
- Opening a missing path with a trailing slash raises `NotADirectoryError` on Windows, `FileNotFoundError` on Linux and `OSError` `EINVAL` on macOS.
- A guest with a writable grant or a private root can delete a file the host gave the read-only attribute.

## What the stdlib zip means

The standard library and the packages' Python code are bytecode in one read-only zip, `python-stdlib.zip`, seen by the guest at `/usr/local/lib/python315.zip`. That keeps the set small and the start fast, and it has these consequences:

- Tracebacks into the stdlib show no source line. `inspect.getsource`, `linecache`, `pdb` and `pydoc` have no source for it.
- `os.path.exists` of a stdlib module's `__file__` is false, and the zip's path cannot be listed.
- Tracebacks and warnings name a module by its full zip path, such as `/usr/local/lib/python315.zip/pandas/core/frame.py`.
- `importlib.metadata` gives each package's name, version and entry points, and `packages_distributions()` maps each import name to its package. `files()` gives `None`, because the zip keeps no `RECORD`.
- `importlib.resources.files()` on a package in the zip gives the runtime's own reader, not a `zipfile.Path`. It lacks `root`, `at`, `glob`, `rglob` and a few more of `zipfile.Path`'s members.
- The packages' own `tests` folders are not in the zip.
- The snapshot runs only beside the exact stdlib zip it was built against, because zipimport's file offsets are part of the snapshot.
- On the plain reactor, `zipimport._zip_directory_cache` and a zipimporter's `_get_files()` list only a package's own `__init__` files until a program imports the package or reads a file in it. So jinja2's `PackageLoader.list_templates()` lists nothing for a package in the zip that was never imported. Import the package first.
- An object a program stores in zipimport's cached directory of the stdlib zip is never finalized: the interpreter keeps that directory until the instance is discarded.

See also [Troubleshooting](../how-to/troubleshooting.md) and [The security model](../explanation/security-model.md).
