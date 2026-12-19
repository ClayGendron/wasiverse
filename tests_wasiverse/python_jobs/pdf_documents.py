"""Golden job: PDF documents with fpdf2.

Usage: pdf_documents.py <data dir> <out dir>. The out dir stays empty: every document is built in
memory, as a call with nothing writable can, and each is made with a fixed creation date.

fpdf2 deflates embedded fonts, images, colour profiles and CID maps whatever `set_compression`
says, and a deflated stream's bytes depend on the zlib that wrote it. So a document's whole bytes
are printed (length and SHA-256) only for the one made of core fonts, with no image and no
gradient, and compression off. Every other document is printed as pypdf reads it back: its page
count, each page's text, its outline, each object's dictionary keys, and each stream's decoded
data as length and SHA-256, which do not depend on the zlib that deflated it.

- a letter in the core fonts and their styles, with `cell`, `multi_cell` and `write` with a link,
  a line, a rectangle and an ellipse: the whole-bytes document;
- a report from an `FPDF` subclass with a header and a footer that prints the page number: a
  table with a header row and alignment, `write_html` of headings, a paragraph in bold and
  italic, an ordered and an unordered list, a link and a table, a PNG and a JPEG made by Pillow,
  an SVG drawn as PDF paths, Unicode text in DejaVu Sans from matplotlib's data, and an outline;
  printed compressed and uncompressed;
- the letter encrypted with RC4 under an owner password, read back after pypdf decrypts it.
"""

import datetime
import hashlib
import io
import os
from importlib.metadata import version

import matplotlib
import pypdf
from fpdf import FPDF
from fpdf.fonts import FontFace
from PIL import Image, ImageDraw

print(
    "versions",
    *(f"{name}={version(name)}" for name in ("fpdf2", "pypdf", "pillow", "fonttools")),
)
WHEN = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)
DEJAVU = os.path.join(matplotlib.get_data_path(), "fonts", "ttf", "DejaVuSans.ttf")
SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80" viewBox="0 0 120 80">
<rect x="4" y="4" width="112" height="72" rx="8" fill="#e0ecf8" stroke="#1f4e79" stroke-width="2"/>
<circle cx="40" cy="40" r="22" fill="#f4b183"/>
<path d="M70 60 L90 20 L110 60 Z" fill="#a9d18e" stroke="#385723"/>
<text x="10" y="74" font-size="9" fill="#1f4e79">svg</text>
</svg>"""


def digest(data):
    data = data.encode() if isinstance(data, str) else bytes(data)
    return f"{len(data)} {hashlib.sha256(data).hexdigest()[:16]}"


def picture(fmt):
    image = Image.new("RGB", (64, 48), "white")
    draw = ImageDraw.Draw(image)
    for i in range(0, 64, 8):
        draw.rectangle((i, 0, i + 3, 47), fill=(i * 4, 120, 255 - i * 4))
    draw.ellipse((16, 8, 48, 40), outline=(20, 20, 20), width=3)
    buf = io.BytesIO()
    image.save(buf, format=fmt)
    return buf.getvalue()


def letter(compress=True):
    pdf = FPDF()
    pdf.set_creation_date(WHEN)
    pdf.set_compression(compress)
    pdf.set_title("A letter")
    pdf.set_author("wasi-python")
    pdf.add_page()
    for family in ("helvetica", "times", "courier"):
        for style in ("", "B", "I", "BI"):
            pdf.set_font(family, style, 12)
            pdf.cell(
                0,
                7,
                f"{family} {style or 'regular'}: Grüße, café, ½ £",
                new_x="LMARGIN",
                new_y="NEXT",
            )
    pdf.set_font("helvetica", "", 11)
    pdf.multi_cell(0, 6, "A paragraph that wraps over several lines. " * 6, align="J")
    pdf.write(6, "Read more at ")
    pdf.set_text_color(0, 0, 200)
    pdf.write(6, "example.org", link="https://example.org/")
    pdf.set_text_color(0)
    pdf.ln(10)
    pdf.set_draw_color(30, 60, 120)
    pdf.set_line_width(0.6)
    pdf.line(10, pdf.get_y(), 200, pdf.get_y())
    pdf.set_fill_color(220, 230, 245)
    pdf.rect(10, pdf.get_y() + 4, 60, 30, style="DF")
    pdf.ellipse(80, pdf.get_y() + 4, 50, 30, style="D")
    return pdf


class Report(FPDF):
    def header(self):
        self.set_font("helvetica", "B", 10)
        self.cell(0, 8, "Quarterly report", align="R", new_x="LMARGIN", new_y="NEXT")

    def footer(self):
        self.set_y(-15)
        self.set_font("helvetica", "I", 8)
        self.cell(0, 10, f"Page {self.page_no()} of {{nb}}", align="C")


def report(compress):
    pdf = Report()
    pdf.set_creation_date(WHEN)
    pdf.set_compression(compress)
    pdf.add_font("DejaVu", "", DEJAVU)
    pdf.add_page()
    pdf.start_section("Sales")
    pdf.set_font("helvetica", "", 10)
    rows = [("Region", "Q1", "Q2"), ("North", "120", "131"), ("South", "95", "102")]
    with pdf.table(
        text_align=("LEFT", "RIGHT", "RIGHT"),
        headings_style=FontFace(emphasis="BOLD", fill_color=(200, 220, 255)),
    ) as table:
        for row in rows:
            cells = table.row()
            for value in row:
                cells.cell(value)
    pdf.ln(4)
    pdf.start_section("Notes")
    pdf.write_html(
        "<h1>Notes</h1><h2>This quarter</h2>"
        "<p>Sales rose in <b>every</b> region, <i>most</i> in the east.</p>"
        "<ol><li>North</li><li>South</li></ol><ul><li>East</li><li>West</li></ul>"
        '<p>See <a href="https://example.org/report">the full report</a>.</p>'
        '<table border="1"><thead><tr><th>Item</th><th>Count</th></tr></thead>'
        "<tbody><tr><td>apples</td><td>3</td></tr><tr><td>pears</td><td>5</td></tr></tbody>"
        "</table>"
    )
    pdf.add_page()
    pdf.start_section("Pictures")
    pdf.image(io.BytesIO(picture("PNG")), x=10, y=30, w=40)
    pdf.image(io.BytesIO(picture("JPEG")), x=60, y=30, w=40)
    pdf.image(io.BytesIO(SVG), x=110, y=30, w=60)
    pdf.set_y(90)
    pdf.set_font("DejaVu", "", 12)
    pdf.multi_cell(0, 7, "Unicode: Ελληνικά, Кириллица, ∑ ∫ √ ≠, → ← ↑ ↓")
    return pdf


def read_back(label, data, password=None):
    reader = pypdf.PdfReader(io.BytesIO(data))
    if password is not None:
        print(label, "encrypted", reader.is_encrypted, "decrypt", reader.decrypt(password).name)
    print(label, "pages", len(reader.pages))
    for n, page in enumerate(reader.pages, 1):
        print(label, "page", n, repr(page.extract_text()))
    print(label, "outline", [item.title for item in reader.outline if not isinstance(item, list)])
    for generation, numbers in sorted(reader.xref.items()):
        for number in sorted(numbers):
            obj = reader.get_object(pypdf.generic.IndirectObject(number, generation, reader))
            if isinstance(obj, pypdf.generic.StreamObject):
                keys = sorted(k for k in obj if k not in ("/Length", "/Filter", "/DecodeParms"))
                print(label, "object", number, keys, "stream", digest(obj.get_data()))
            elif isinstance(obj, pypdf.generic.DictionaryObject):
                print(label, "object", number, sorted(obj))
            else:
                print(label, "object", number, type(obj).__name__)


plain = bytes(letter(compress=False).output())
print("letter uncompressed bytes", digest(plain))
read_back("letter", plain)
for compress in (False, True):
    label = f"report {'compressed' if compress else 'uncompressed'}"
    read_back(label, bytes(report(compress).output()))
sealed = letter()
sealed.set_encryption(owner_password="owner-password")
read_back("rc4", bytes(sealed.output()), password="")
print("jpeg", digest(picture("JPEG")))
