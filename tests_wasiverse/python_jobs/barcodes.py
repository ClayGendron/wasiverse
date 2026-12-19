"""Golden job: barcodes with python-barcode.

Usage: barcodes.py <data dir> <out dir> (both unused). python-barcode makes each barcode it names
in `PROVIDED_BARCODES` from valid data and writes its SVG, text included; `ImageWriter` draws a
PNG without its text, which Pillow reads back; an ISBN-10 becomes its EAN-13, a GS1-128 code
carries its function character; a wrong check digit and a character a code cannot hold raise as
python-barcode says. Long output is printed as its length and SHA-256; an image as its mode, size
and the SHA-256 of its pixels.
"""

import hashlib
import io
from importlib.metadata import version

import barcode
from barcode.errors import BarcodeError
from barcode.writer import ImageWriter
from PIL import Image

print("versions", f"python-barcode={version('python-barcode')}")

DATA = {
    "codabar": "A40156B",
    "code128": "Example Code 128 998866",
    "code39": "EXAMPLE CODE 39",
    "ean": "5901234123457",
    "ean13": "5901234123457",
    "ean13-guard": "5901234123457",
    "ean14": "12345678911230",
    "ean8": "40267708",
    "ean8-guard": "40267708",
    "gs1": "978316148410",
    "gs1_128": "(01)09501101530003(17)261231",
    "gtin": "12345678911230",
    "isbn": "978-3-16-148410-0",
    "isbn10": "3-12-517154-7",
    "isbn13": "978-3-16-148410-0",
    "issn": "0317-8471",
    "itf": "12341234",
    "jan": "4901234567894",
    "nw-7": "A40156B",
    "pzn": "487780",
    "upc": "036000291452",
    "upca": "036000291452",
}


def digest(data):
    return f"{len(data)} {hashlib.sha256(data).hexdigest()[:16]}"


print("provided", barcode.PROVIDED_BARCODES)
for name in barcode.PROVIDED_BARCODES:
    code = barcode.get(name, DATA[name])
    svg = io.BytesIO()
    code.write(svg)
    print(name, type(code).__name__, code.get_fullcode(), digest(svg.getvalue()))

code = barcode.get("ean13", "5901234123457", writer=ImageWriter())
png = io.BytesIO()
code.write(png, options={"write_text": False, "module_height": 10.0})
img = Image.open(png)
print("png", img.format, img.mode, img.size, hashlib.sha256(img.tobytes()).hexdigest()[:16])

isbn = barcode.get("isbn10", "3-12-517154-7")
print("isbn10", str(isbn), isbn.get_fullcode())
gs1 = barcode.get("gs1_128", "(01)09501101530003")
print("gs1_128", repr(gs1.get_fullcode()), repr(gs1.code[0]))
ERRORS = (
    ("ean13", "5901234123458"),
    ("ean13", "590123412345X"),
    ("ean13", "59012341234X"),
    ("itf", "1234123"),
    ("ean8", "4026770"),
    ("upca", "03600029145"),
    ("pzn", "48778"),
    ("code39", "lower-case ä"),
    ("codabar", "40156"),
)
for name, data in ERRORS:
    try:
        print("error", name, data, barcode.get(name, data).get_fullcode())
    except (BarcodeError, KeyError, ValueError) as e:
        print("error", name, data, type(e).__name__, e)
