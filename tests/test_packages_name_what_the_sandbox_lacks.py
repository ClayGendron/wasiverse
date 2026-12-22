"""Where a package of the `python` program needs what the sandbox or the set does not have (a
thread, a process, the network, a compiled package the set does not carry, a writable home), it
fails at once with an exception that names what is missing, and what it can do without works.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._python_program_cases import printed, python, python_json

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

# An import of scikit-learn and a load, with room; a hang ends here.
HEAVY = {"max_fuel": 80 * 10**9}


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


SEALED = """
import io, json
import pypdf
from fpdf import FPDF
pdf = FPDF()
pdf.set_encryption(owner_password="owner", user_password="user")
pdf.add_page()
pdf.set_font("helvetica", size=12)
pdf.cell(text="sealed with RC4")
reader = pypdf.PdfReader(io.BytesIO(bytes(pdf.output())))
opened = reader.decrypt("user").name
print(json.dumps([reader.is_encrypted, opened, reader.pages[0].extract_text()]))
"""


def test_a_pdf_encrypted_without_cryptography_opens_with_its_password(
    artifacts_ready: Path,
) -> None:
    """The set has no `cryptography`, so fpdf2 encrypts with RC4, which is code of its own."""
    assert python_json(SEALED) == [True, "USER_PASSWORD", "sealed with RC4"]


HOME = "import os\nprint(os.environ['HOME'])\n"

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
