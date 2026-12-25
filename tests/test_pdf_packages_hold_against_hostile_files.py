"""pdfminer.six, pdfplumber, and reportlab in the `python` program meet a file or an expression made
to harm the program that reads it: a PDF whose object is a reference to itself, a PDF whose image
is named after a path, and an expression that reaches past reportlab's restricted evaluator.
"""

from __future__ import annotations

from pathlib import Path

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._python_program_cases import python_json

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

# Room for the imports and a page of text. A reader that never ends runs out of it in seconds.
SMALL = {"max_fuel": 20 * 10**9}

MAKE_PDF = """
import io, json, logging, os
logging.disable(logging.CRITICAL)

def pdf(*objs):
    data = bytearray(b"%PDF-1.4\\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(data))
        data += b"%d 0 obj\\n" % i + o + b"\\nendobj\\n"
    xref = len(data)
    data += b"xref\\n0 %d\\n0000000000 65535 f \\n" % (len(objs) + 1)
    for o in offsets:
        data += b"%010d 00000 n \\n" % o
    data += b"trailer\\n<< /Size %d /Root 1 0 R >>\\n" % (len(objs) + 1)
    return io.BytesIO(bytes(data + b"startxref\\n%d\\n%%%%EOF\\n" % xref))

def stream(data, attrs=b""):
    return b"<< /Length %d" % len(data) + attrs + b" >>\\nstream\\n" + data + b"\\nendstream"

def page(attrs, contents, *more):
    return pdf(b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R "
               + attrs + b" >>", stream(contents), *more)
"""

# Object 5 is a reference to object 5, or object 5 and object 6 are references to each other. Each
# is met as a font of the page, or as the box of a font.
REFERENCES = (
    MAKE_PDF
    + """
import pdfplumber
from pdfminer.high_level import extract_text

HELLO = b"BT /F1 12 Tf 10 100 Td (Hello) Tj ET"
PLAIN = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
BOXED = (b"<< /Type /Font /Subtype /Type1 /BaseFont /T /FirstChar 72 /LastChar 111 /Widths ["
         + b"500 " * 40 + b"] /FontDescriptor << /Type /FontDescriptor /FontName /T /Flags 32"
         b" /FontBBox 5 0 R /Ascent 800 /Descent -200 >> >>")
FONTS = b"/Resources << /Font << /F1 7 0 R /F2 5 0 R >> >>"
out = {}
for name, five, font in (("itself", b"5 0 R", PLAIN), ("a pair", b"6 0 R", PLAIN),
                         ("a box", b"5 0 R", BOXED)):
    fonts = FONTS if font is PLAIN else FONTS.replace(b" /F2 5 0 R", b"")
    made = page(fonts, HELLO, five, b"5 0 R", font)
    out[name] = [extract_text(made).strip()]
    with pdfplumber.open(made) as doc:
        out[name].append(doc.pages[0].extract_text())
print(json.dumps(out))
"""
)


def test_a_pdf_object_that_refers_to_itself_does_not_hold_the_reader(
    artifacts_ready: Path,
) -> None:
    """pdfminer.six and pdfplumber read the text of a page beside a reference that leads back to
    itself, where they followed it until the run's limit ended them."""
    assert python_json(REFERENCES, **SMALL) == {
        "itself": ["Hello", "Hello"],
        "a pair": ["Hello", "Hello"],
        "a box": ["Hello", "Hello"],
    }


# The name of an image in a PDF is any text, and `#2F` in it is a slash.
IMAGES = (
    MAKE_PDF
    + """
from pdfminer.high_level import extract_text_to_fp

IMAGE = stream(b"not a real JPEG", b" /Type /XObject /Subtype /Image /Width 1 /Height 1"
               b" /ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /DCTDecode")
os.makedirs("/work/images")
out = {}
for name in (b"Im1", b"..#2Fup", b"#2Fwork#2Froot", b"..", b"..#5Cback"):
    names = b"/Resources << /XObject << /" + name + b" 5 0 R >> >>"
    made = page(names, b"q 10 0 0 10 0 0 cm /" + name + b" Do Q", IMAGE)
    before = {os.path.join(d, f) for d, _, fs in os.walk("/work") for f in fs}
    extract_text_to_fp(made, io.StringIO(), output_dir="/work/images")
    after = {os.path.join(d, f) for d, _, fs in os.walk("/work") for f in fs}
    out[name.decode()] = sorted(after - before)
print(json.dumps(out))
"""
)


def test_an_image_named_after_a_path_is_exported_into_its_folder(artifacts_ready: Path) -> None:
    """pdfminer.six writes each image it exports into the folder it was given, whatever path the
    PDF names the image after."""
    assert python_json(IMAGES, root=True, **SMALL) == {
        "Im1": ["/work/images/Im1.jpg"],
        "..#2Fup": ["/work/images/up.jpg"],
        "#2Fwork#2Froot": ["/work/images/root.jpg"],
        "..": ["/work/images/image.jpg"],
        "..#5Cback": ["/work/images/back.jpg"],
    }


# `format_map` reads any attribute that its own small language names. The other three ask for far
# more memory than a run has.
EXPRESSIONS = """
import json
from reportlab.lib.rl_safe_eval import BadCode, rl_safe_eval
out = {}
for text in ('1 + 1', '"{x.__class__.__base__}".format_map({"x": 1})', '1 << 10**10',
             '"%1000000000s" % 1', '"%*d" % (10**9, 1)'):
    try:
        value = rl_safe_eval(text, {}, {})
        out[text] = value if value == 2 else "evaluated"
    except BadCode:
        out[text] = "refused"
print(json.dumps(out))
"""


def test_reportlabs_evaluator_refuses_what_reaches_past_it(artifacts_ready: Path) -> None:
    """reportlab's restricted evaluator, which computes an expression a program hands it under rules
    of its own, refuses one that reads an object's private attributes and one that would use up
    the run's memory."""
    assert python_json(EXPRESSIONS, **SMALL) == {
        "1 + 1": 2,
        '"{x.__class__.__base__}".format_map({"x": 1})': "refused",
        "1 << 10**10": "refused",
        '"%1000000000s" % 1': "refused",
        '"%*d" % (10**9, 1)': "refused",
    }
