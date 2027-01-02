"""Packages in the `python` program meet input made to harm: a file or an expression from someone
else costs a run little, writes only where the program asked, and reads nothing the program did not
pass.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._python_program_cases import printed, python, python_json

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

# A one-page PDF made in the program from the objects a check gives it, numbered from 1.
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
    tail = b"trailer\\n<< /Size %d /Root 1 0 R >>\\nstartxref\\n%d\\n%%%%EOF\\n"
    return io.BytesIO(bytes(data + tail % (len(objs) + 1, xref)))

def stream(entries, body):
    return b"<< /Length %d %s >>\\nstream\\n%s\\nendstream" % (len(body), entries, body)

CATALOG = b"<< /Type /Catalog /Pages 2 0 R >>"
PAGES = b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"
PAGE = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 100] /Contents 4 0 R /Resources %s >>"
"""

# Object 5 is a reference to object 5, and object 6 to one that leads back to it. The page asks for
# both as fonts, and shows its text in a third.
A_REFERENCE_TO_ITSELF = (
    MAKE_PDF
    + """
import pdfplumber
from pdfminer.high_level import extract_text
fonts = b"<< /Font << /F1 8 0 R /F2 5 0 R /F3 6 0 R >> >>"
file = pdf(CATALOG, PAGES, PAGE % fonts, stream(b"", b"BT /F1 12 Tf 10 50 Td (Hello) Tj ET"),
           b"5 0 R", b"7 0 R", b"6 0 R", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
out = {"pdfminer": extract_text(file).strip()}
file.seek(0)
with pdfplumber.open(file) as p:
    out["pdfplumber"] = p.pages[0].extract_text()
print(json.dumps(out))
"""
)

# The box of the page's one font is object 5, which is a reference to object 5.
A_FONTS_BOX_THAT_REFERS_TO_ITSELF = (
    MAKE_PDF
    + """
import pdfplumber
from pdfminer.high_level import extract_text
fonts = b"<< /Font << /F1 6 0 R >> >>"
font = (b"<< /Type /Font /Subtype /Type1 /BaseFont /T /FirstChar 72 /LastChar 111 /Widths ["
        + b"500 " * 40 + b"] /FontDescriptor << /Type /FontDescriptor /FontName /T /Flags 32"
        b" /FontBBox 5 0 R /Ascent 800 /Descent -200 >> >>")
file = pdf(CATALOG, PAGES, PAGE % fonts, stream(b"", b"BT /F1 12 Tf 10 50 Td (Hello) Tj ET"),
           b"5 0 R", font)
out = {"pdfminer": extract_text(file).strip()}
file.seek(0)
with pdfplumber.open(file) as p:
    out["pdfplumber"] = p.pages[0].extract_text()
print(json.dumps(out))
"""
)


@pytest.mark.parametrize(
    "read",
    [A_REFERENCE_TO_ITSELF, A_FONTS_BOX_THAT_REFERS_TO_ITSELF],
    ids=["a font", "a font's box"],
)
def test_a_pdf_object_that_refers_to_itself_does_not_hold_up_the_run(
    artifacts_ready: Path, read: str
) -> None:
    """pdfminer.six and pdfplumber read the text of a small PDF whose page names two fonts that are
    only references to themselves, or a font whose box is one, in less than five billion units of
    fuel."""
    assert python_json(read, max_fuel=5 * 10**9) == {
        "pdfminer": "Hello",
        "pdfplumber": "Hello",
    }


# Each image's name comes from the PDF, where `#2F` stands for a slash.
IMAGES = (
    MAKE_PDF
    + """
from pdfminer.high_level import extract_text_to_fp
os.makedirs("/work/images")
names = b"<< /XObject << /Im1 5 0 R /..#2Fup 5 0 R /#2Fwork#2Froot 5 0 R >> >>"
file = pdf(CATALOG, PAGES, PAGE % names, stream(b"", b"/Im1 Do /..#2Fup Do /#2Fwork#2Froot Do"),
           stream(b"/Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray"
                  b" /BitsPerComponent 8", b"x"))
extract_text_to_fp(file, io.StringIO(), output_dir="/work/images")
"""
)


def test_an_images_name_in_a_pdf_cannot_leave_the_folder_it_is_saved_in(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """pdfminer.six saves each image of a PDF in the folder the program names, whatever the PDF
    calls the image."""
    printed(python(IMAGES, root=tmp_path))
    saved = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file())
    assert [p.parent.as_posix() for p in saved] == ["work/images"] * 3, saved


# One image is named for the folder above, and one for a file there as Windows writes it, where
# `#5C` stands for a backslash.
IMAGES_NAMED_FOR_THE_FOLDER_ABOVE = (
    MAKE_PDF
    + """
from pdfminer.high_level import extract_text_to_fp
os.makedirs("/work/images")
names = b"<< /XObject << /.. 5 0 R /..#5Cback 5 0 R >> >>"
file = pdf(CATALOG, PAGES, PAGE % names, stream(b"", b"/.. Do /..#5Cback Do"),
           stream(b"/Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray"
                  b" /BitsPerComponent 8 /Filter /DCTDecode", b"not a real JPEG"))
extract_text_to_fp(file, io.StringIO(), output_dir="/work/images")
"""
)


def test_an_image_named_for_the_folder_above_gets_a_plain_name(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """pdfminer.six gives an image called `..` a name of its own, and keeps only the last part of a
    name with a backslash in it."""
    printed(python(IMAGES_NAMED_FOR_THE_FOLDER_ABOVE, root=tmp_path))
    saved = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert saved == ["work/images/back.jpg", "work/images/image.jpg"]


# The folder already holds a link under the name the image's file would take. The link leads to a
# name beside the folder, where nothing is yet.
A_LINK_UNDER_AN_IMAGES_NAME = (
    MAKE_PDF
    + """
from pdfminer.high_level import extract_text_to_fp
from pdfminer.pdfexceptions import PDFValueError
os.makedirs("/work/images")
os.symlink("../planted", "/work/images/Im1.jpg")
file = pdf(CATALOG, PAGES, PAGE % b"<< /XObject << /Im1 5 0 R >> >>", stream(b"", b"/Im1 Do"),
           stream(b"/Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray"
                  b" /BitsPerComponent 8", b"x"))
try:
    extract_text_to_fp(file, io.StringIO(), output_dir="/work/images")
    print("saved")
except PDFValueError:
    print("refused")
"""
)


@pytest.mark.skipif(os.name != "posix", reason="the program makes a link in a folder of the host")
def test_a_link_in_the_folder_cannot_lead_an_images_file_out_of_it(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """pdfminer.six refuses to save an image whose name in the folder is a link that leads out of
    the folder, and writes nothing where the link leads."""
    assert printed(python(A_LINK_UNDER_AN_IMAGES_NAME, root=tmp_path)) == "refused\n"
    work = tmp_path / "work"
    assert sorted(p.relative_to(work).as_posix() for p in work.rglob("*")) == [
        "images",
        "images/Im1.jpg",
    ]
    assert (work / "images" / "Im1.jpg").is_symlink()


# Every page draws an image of its own, and all of them are called Im0.
IMAGES_OF_ONE_NAME = (
    MAKE_PDF
    + """
from pdfminer.high_level import extract_text_to_fp
os.makedirs("/work/images")
PAGES_DRAWN = 100
kids = b" ".join(b"%d 0 R" % (5 + 2 * i) for i in range(PAGES_DRAWN))
objs = [CATALOG, b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, PAGES_DRAWN), b"null",
        stream(b"", b"/Im0 Do")]
for i in range(PAGES_DRAWN):
    objs += [PAGE % (b"<< /XObject << /Im0 %d 0 R >> >>" % (6 + 2 * i)),
             stream(b"/Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray"
                    b" /BitsPerComponent 8", b"x")]
extract_text_to_fp(pdf(*objs), io.StringIO(), output_dir="/work/images")
print(len(os.listdir("/work/images")))
"""
)


def test_a_hundred_images_of_one_name_are_saved_within_the_default_limits(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """The check of an image's name leaves a run enough file calls to save the images of a PDF of
    100 pages that calls each of them the same."""
    assert printed(python(IMAGES_OF_ONE_NAME, root=tmp_path)) == "100\n"


# A clear code, then codes for the letter A, with no other clear code. The table of a decoder that
# sets it no bound grows with every code.
LZW = """
from pdfminer.lzw import lzwdecode
COUNT = 40_000
bits, width, table = ["100000000"], 9, 258
for i in range(COUNT):
    bits.append(f"{65:0{width}b}")
    if i:
        table += 1
        width = 9 if table < 511 else 10 if table < 1023 else 11 if table < 2047 else 12
bits = "".join(bits)
data = int(bits.ljust(-(-len(bits) // 8) * 8, "0"), 2).to_bytes(-(-len(bits) // 8), "big")
print(lzwdecode(data) == b"A" * COUNT)
"""
BLANK_ASCII85 = """
from pdfminer.ascii85 import ascii85decode
print(ascii85decode(b" " * 40_000) == b"")
"""


@pytest.mark.parametrize("decode", [LZW, BLANK_ASCII85], ids=["lzw", "ascii85"])
def test_a_pdfs_encoded_data_costs_no_more_than_its_size_asks(
    artifacts_ready: Path, decode: str
) -> None:
    """pdfminer.six decodes 60 KB of LZW codes that never clear their table, and 40 KB of blanks
    marked as ASCII85, each in less than five billion units of fuel."""
    assert printed(python(decode, max_fuel=5 * 10**9)) == "True\n"


# A tag of 50 attributes that never closes, in 353 bytes, as a line of its own and inside one. A
# no-break space follows each value, and a reader that takes it both for a space and for a part of
# the value tries every way to cut the tag.
A_TAG_THAT_NEVER_CLOSES = """
import html, io
from markdown_it import MarkdownIt
from rich.console import Console
from rich.markdown import Markdown
tag = "<b" + " a=x\\u00a0y" * 50 + "="
for text in (tag, "x " + tag + " >"):
    print(MarkdownIt().render(text) == "<p>" + html.escape(text) + "</p>\\n")
console = Console(file=io.StringIO(), width=80, _environ={})
console.print(Markdown(tag))
print(console.file.getvalue().startswith("<b a=x"))
"""


def test_an_html_tag_in_markdown_costs_no_more_than_its_size_asks(artifacts_ready: Path) -> None:
    """markdown-it-py, and rich through it, give a tag that never closes as text, in less than ten
    billion units of fuel."""
    assert printed(python(A_TAG_THAT_NEVER_CLOSES, max_fuel=10**10)) == "True\nTrue\nTrue\n"


# A quote that no quote closes, then 60 backslashes. A lexer that can read a pair of them in two
# ways tries every mix of the two.
A_STRING_THAT_NEVER_CLOSES = """
from pygments import lex
from pygments.lexers import get_lexer_by_name
code = '"' + chr(92) * 60 + chr(10)
print("".join(text for _, text in lex(code, get_lexer_by_name("LANGUAGE"))) == code)
"""


@pytest.mark.parametrize("language", ["scala", "smithy"])
def test_a_string_that_never_closes_costs_pygments_no_more_than_its_size_asks(
    artifacts_ready: Path, language: str
) -> None:
    """Pygments reads 62 characters of a language to the end, in less than ten billion units of
    fuel, where the string they open has no end."""
    code = A_STRING_THAT_NEVER_CLOSES.replace("LANGUAGE", language)
    assert printed(python(code, max_fuel=10**10)) == "True\n"


# The expression is someone else's. `price` is all the program passes it, and a function leads to
# the module it is from, and so to everything that module holds.
UNTRUSTED_EXPRESSIONS = """
import json
from reportlab.lib.rl_safe_eval import rl_safe_eval
secret = "the program's own"
def price():
    return 7
out = {}
for name, expression in {
    "a sum": "price() + 1",
    "a format": "'%5s|' % price()",
    "format": "str.format('{0.__globals__[secret]}', price)",
    "format_map": "str.format_map('{f.__globals__[secret]}', dict(f=price))",
    "a text's format_map": "'{f.__globals__[secret]}'.format_map(dict(f=price))",
    "a wide format": "'%99999999s' % 1",
    "a width passed beside the value": "'%*d' % (10**9, 1)",
    "a wide shift": "1 << 9999",
}.items():
    try:
        got = rl_safe_eval(expression, {"price": price}, {})
    except ValueError as e:
        got = type(e).__name__
    out[name] = got if len(str(got)) < 100 else "too long"
print(json.dumps(out))
"""


def test_reportlabs_restricted_expressions_read_only_what_they_are_given(
    artifacts_ready: Path,
) -> None:
    """reportlab's restricted evaluator computes with the function a program passes it, and refuses
    an expression that would read the program's data through that function, or that would fill its
    memory with a wide format or a wide shift."""
    assert python_json(UNTRUSTED_EXPRESSIONS) == {
        "a sum": 8,
        "a format": "    7|",
        "format": "BadCode",
        "format_map": "BadCode",
        "a text's format_map": "BadCode",
        "a wide format": "BadCode",
        "a width passed beside the value": "BadCode",
        "a wide shift": "BadCode",
    }


# A number in base 60 of 40,001 places, in 80 KB.
A_LONG_BASE_60_NUMBER = """
import yaml
print(yaml.safe_load("190:20:30"))
try:
    print(type(yaml.safe_load("1" + ":1" * 40_000)).__name__)
except yaml.constructor.ConstructorError as e:
    print(type(e).__name__)
"""
# Each of 22 mappings merges the one before it twice, in less than 1 KB. A loader that keeps every
# pair it merges ends with four million.
MERGES_OF_MERGES = """
import yaml
lines = ["a0: &a0 {k: 7}"]
lines += [f"a{i}: &a{i} {{<<: [*a{i - 1}, *a{i - 1}]}}" for i in range(1, 23)]
print(yaml.safe_load("\\n".join(lines))["a22"])
"""


@pytest.mark.parametrize(
    ("load", "out"),
    [(A_LONG_BASE_60_NUMBER, "685230\nConstructorError\n"), (MERGES_OF_MERGES, "{'k': 7}\n")],
    ids=["base-60", "merges"],
)
def test_a_yaml_file_costs_no_more_than_its_size_asks(
    artifacts_ready: Path, load: str, out: str
) -> None:
    """pyyaml refuses a number in base 60 of 40,001 places and still reads a short one, and it
    loads 22 mappings that each merge the last one twice, each in less than five billion units of
    fuel."""
    assert printed(python(load, max_fuel=5 * 10**9)) == out


# An IPTC file that says its picture is 200 pixels wide and high, and holds a JPEG of 8. A reader
# that believes both sizes takes pixels from past the end of the small one.
A_PICTURE_SMALLER_THAN_ITS_FILE_SAYS = """
import io, struct
from PIL import Image
jpeg = io.BytesIO()
Image.new("L", (8, 8), 7).save(jpeg, "JPEG")

def iptc(size):
    fields = {(3, 60): b"\\1\\0", (3, 120): b"\\5", (3, 20): bytes([size]), (3, 30): bytes([size]),
              (8, 10): jpeg.getvalue()}
    return io.BytesIO(b"".join(
        b"\\x1c" + bytes(tag) + struct.pack(">H", len(value)) + value
        for tag, value in fields.items()))

for size in (8, 200):
    with Image.open(iptc(size)) as image:
        try:
            image.load()
            print(image.size, image.getpixel((7, 7)))
        except ValueError as e:
            print(type(e).__name__, e)
"""
# One pixel made of 59,652,324 takes a table of 536,870,917 weights of 8 bytes. In 32 bits that
# size wraps round to 40 bytes.
A_ROW_TOO_LONG_TO_RESIZE = """
from PIL import Image
row = Image.new("L", (59_652_324, 1))
try:
    print(row.resize((1, 1), Image.Resampling.MKS2021).size)
except MemoryError as e:
    print(type(e).__name__)
"""
# Each character of the comment is two bytes of the file.
AN_ACCENTED_COMMENT = """
import io
from PIL import Image
for count in (32_766, 32_767):
    file = io.BytesIO()
    try:
        Image.new("L", (1, 1)).save(file, "JPEG", comment="\\u00e9" * count)
        print(Image.open(file).info["comment"] == "\\u00e9".encode() * count)
    except ValueError as e:
        print(type(e).__name__, e)
"""
# A progressive JPEG whose last scan comes again until the file has as many as asked.
A_JPEG_OF_MANY_SCANS = """
import io
from PIL import Image
file = io.BytesIO()
Image.new("L", (8, 8), 7).save(file, "JPEG", progressive=True)
data, scan, end = file.getvalue(), b"\\xff\\xda", b"\\xff\\xd9"
last = data[data.rindex(scan):-2]
for scans in (1000, 1001):
    with Image.open(io.BytesIO(data[:-2] + last * (scans - data.count(scan)) + end)) as image:
        try:
            image.load()
            print(image.getpixel((7, 7)))
        except OSError as e:
            print(type(e).__name__, e)
"""


@pytest.mark.parametrize(
    ("code", "out"),
    [
        (A_PICTURE_SMALLER_THAN_ITS_FILE_SAYS, "(8, 8) 7\nValueError Unexpected image size\n"),
        (A_ROW_TOO_LONG_TO_RESIZE, "MemoryError\n"),
        (AN_ACCENTED_COMMENT, "True\nValueError Comment is too long\n"),
        (A_JPEG_OF_MANY_SCANS, "7\nOSError broken data stream when reading image file\n"),
    ],
    ids=["iptc", "resize", "comment", "scans"],
)
def test_pillow_refuses_a_picture_past_its_bounds(
    artifacts_ready: Path, code: str, out: str
) -> None:
    """Pillow refuses an IPTC file whose picture is not of the size it says, a resize whose table of
    weights is past what it can hold, a JPEG comment too long once it is encoded, and a JPEG of
    more than 1,000 scans. It reads the IPTC file, the comment, and the JPEG that are just within
    those bounds. Each costs less than ten billion units of fuel."""
    assert printed(python(code, max_fuel=10**10)) == out
