"""Each golden job prints in the sandbox what native CPython prints at the same package versions.

A job exercises one family of packages the way a program would use them: numpy and pandas over a
CSV, scipy's solvers, scikit-learn's models, statsmodels' fits, Matplotlib's and seaborn's
figures, the PDF, Excel, Word and PowerPoint writers, lxml, regex, pydantic and the rest. Its
expected output was recorded by native Python, so a wrong number, a missing codec or a broken
compiled module in the program shows as a changed line. Jobs that draw print a hash of the
figure's pixels, so equal output means equal pixels.

Each job runs as a user runs `python` with a folder of their own as its writable `/`. The jobs are
slow for a test: about two minutes for all of them on one worker.
"""

from __future__ import annotations

import hashlib
import re
import struct
import zlib
from pathlib import Path

import pytest

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready
from tests_wasiverse._python_program_cases import (
    MPL_ENV,
    difference,
    expected,
    place_job,
    rendered,
    run_job,
)

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

pytestmark = pytest.mark.slow

# A job runs far longer than a usual call: no clock limit and no file-call limit, and a fuel limit
# that ends a run that hangs.
LIMITS = {"timeout_s": None, "max_file_calls": None, "max_fuel": 200 * 10**9}

# The jobs that read and write one folder of their own, with what each needs besides.
PLAIN_JOBS = {
    # numpy, pandas and the standard library's files
    "numpy_csv": {},
    "pandas_csv": {},
    "numpy_random": {},
    "compress": {},
    "zstd_files": {},
    "sqlite": {},
    "callbacks": {},
    "pandas_tz": {},
    # Matplotlib and the libraries its figures use
    "plot_callbacks": {},
    "jpeg_images": {},
    "svg_to_png": {},
    # lxml and regex
    "lxml_xml": {},
    "regex_features": {},
    # the pure-Python packages, one job per family
    "excel": {},
    "pdf": {},
    "markup": {},
    "text_formats": {},
    "modelling": {},
    "symbolic": {},
    "utilities": {},
    "files_from_the_zip": {},
    # scipy
    "scipy_numeric": {},
    "scipy_solvers": {},
    "scipy_lapack": {},
    # scikit-learn and statsmodels
    "machine_learning": {},
    "statistical_models": {},
    # seaborn imports Matplotlib, and reportlab and fpdf2 draw in its DejaVu fonts
    "statistical_plots": {"env": MPL_ENV},
    "pdf_reports": {"env": MPL_ENV},
    "pdf_documents": {"env": MPL_ENV},
    # documents, tables, charts and data
    "documents": {},
    "pdf_tables": {},
    "labelled_arrays": {},
    "vector_drawings": {},
    "plotly_figures": {},
    "vega_charts": {},
    "time_zones": {},
    "terminal_text": {},
    "fake_data": {},
    "web_maps": {},
    "qr_codes": {},
    "barcodes": {},
    "calendars": {},
    "public_holidays": {},
    # the packages compiled from Rust
    "pydantic_models": {},
    "jsonschema_validation": {},
    "calamine_excel": {},
}


@pytest.mark.parametrize("job", sorted(PLAIN_JOBS))
def test_the_job_prints_what_native_python_prints(
    artifacts_ready: Path, tmp_path: Path, job: str
) -> None:
    root = place_job(job, tmp_path / "root")
    done = run_job(job, root, **PLAIN_JOBS[job], **LIMITS)
    why = difference(expected(job), rendered(done, root / "out"))
    assert why is None, f"{job}: {why}"


def test_scipys_edges_need_nothing_writable(artifacts_ready: Path, tmp_path: Path) -> None:
    """Matrix Market through a buffer, Sobol's points, the functions that make `ctypes` values and
    `loadarff`, with every folder read-only: none of them needs a temporary file."""
    job = "scipy_edges"
    root = place_job(job, tmp_path / "root")
    done = run_job(job, root, writable=False, **LIMITS)
    why = difference(expected(job), rendered(done, root / "out"))
    assert why is None, f"{job}: {why}"


# The PNG file a line plot saves, pinned: the same bytes on every host. Native Pillow compresses
# with another zlib, so only its pixels are native's; the file itself is the program's own.
PNG_SHA256 = "d5721c87a6b1862ee9e53b934ee73ad87db2b44fbf02825d816e0f78d602bfc9"


def test_a_saved_line_plot_holds_native_pixels(artifacts_ready: Path, tmp_path: Path) -> None:
    """A line plot's canvas equals native Matplotlib's; the PNG `savefig` writes into the folder
    decodes, on the host, to those same pixels; and its bytes are the pinned ones."""
    job = "plot_line"
    root = place_job(job, tmp_path / "root", "png")
    done = run_job(job, root, "/png/plot.png", env=MPL_ENV, **LIMITS)
    want = expected(job)
    why = difference(want, rendered(done, root / "out"))
    assert why is None, f"{job}: {why}"
    m = re.search(rb"^rgba (\d+)x(\d+)x(\d+) ([0-9a-f]{64})$", want, re.M)
    assert m, "plot_line.expected has no rgba line"
    data = (root / "png" / "plot.png").read_bytes()
    shape, pixels = _decode_png(data)
    assert shape == tuple(int(n) for n in m.groups()[:3]), shape
    assert hashlib.sha256(pixels).hexdigest() == m[4].decode(), "the PNG's pixels differ"
    assert hashlib.sha256(data).hexdigest() == PNG_SHA256


# The PDF a contour figure saves, pinned: the same bytes on every host. Native's differ only in
# the font subset tags, which Matplotlib derives from hash(), 32 bits wide in the sandbox.
PDF_SHA256 = "9f21cc48b8e37f0052745d7c66c3de245ac36db91f42c93f1e219c554f32b990"
PDF_TAG = re.compile(rb"/[A-Z]{1,6}\+")


def test_saved_contours_are_native_svg_and_pdf(artifacts_ready: Path, tmp_path: Path) -> None:
    """Delaunay triangulation, qhull's error, contourpy's three algorithms and a contour figure
    print native's lines; the SVG `savefig` writes is native's file, and the PDF is native's once
    its subset tags are normalized, and is the pinned bytes as written."""
    job = "plot_contour"
    root = place_job(job, tmp_path / "root", "saves")
    done = run_job(job, root, "/saves", env=MPL_ENV, **LIMITS)
    want = expected(job)
    why = difference(want, rendered(done, root / "out"))
    assert why is None, f"{job}: {why}"
    svg_line = re.search(rb"^svg (\d+) ([0-9a-f]{64})$", want, re.M)
    pdf_line = re.search(rb"^pdf (\d+) tags (\d+) ([0-9a-f]{64})$", want, re.M)
    assert svg_line and pdf_line, "plot_contour.expected has no svg or pdf line"
    svg = (root / "saves" / "contour.svg").read_bytes()
    assert (len(svg), hashlib.sha256(svg).hexdigest()) == (int(svg_line[1]), svg_line[2].decode())
    pdf = (root / "saves" / "contour.pdf").read_bytes()
    normalized, tags = PDF_TAG.subn(b"/XXXXXX+", pdf)
    assert (len(normalized), tags, hashlib.sha256(normalized).hexdigest()) == (
        int(pdf_line[1]),
        int(pdf_line[2]),
        pdf_line[3].decode(),
    )
    assert hashlib.sha256(pdf).hexdigest() == PDF_SHA256


def _decode_png(data: bytes) -> tuple[tuple[int, int, int], bytes]:
    """The shape (height, width, channels) and the unfiltered rows of an 8-bit, non-interlaced
    PNG, the kind Matplotlib writes, read with the standard library alone."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "no PNG signature"
    pos, header, idat = 8, b"", []
    while pos < len(data):
        length, kind = struct.unpack(">I4s", data[pos : pos + 8])
        body = data[pos + 8 : pos + 8 + length]
        if kind == b"IHDR":
            header = body
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
        pos += 12 + length
    width, height, depth, colour, _, _, interlace = struct.unpack(">IIBBBBB", header)
    assert depth == 8 and interlace == 0, (depth, interlace)
    bpp = {0: 1, 2: 3, 4: 2, 6: 4}[colour]
    stride = width * bpp
    raw = zlib.decompress(b"".join(idat))
    out = bytearray()
    prev = bytearray(stride)
    for y in range(height):
        kind = raw[y * (stride + 1)]
        row = bytearray(raw[y * (stride + 1) + 1 : (y + 1) * (stride + 1)])
        for i in range(stride):
            left = row[i - bpp] if i >= bpp else 0
            up_left = prev[i - bpp] if i >= bpp else 0
            row[i] = (row[i] + _predict(kind, left, prev[i], up_left)) & 0xFF
        out += row
        prev = row
    return (height, width, bpp), bytes(out)


def _predict(kind: int, left: int, up: int, up_left: int) -> int:
    if kind == 0:
        return 0
    if kind == 1:
        return left
    if kind == 2:
        return up
    if kind == 3:
        return (left + up) >> 1
    assert kind == 4, f"row filter {kind}"
    p = left + up - up_left
    pa, pb, pc = abs(p - left), abs(p - up), abs(p - up_left)
    if pa <= pb and pa <= pc:
        return left
    return up if pb <= pc else up_left
