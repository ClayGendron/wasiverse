# Make QR codes and barcodes

This guide makes QR codes with segno and qrcode-artistic, and barcodes with python-barcode. Each runs in memory, so nothing needs to be writable.

## Make a QR code

`segno.make_qr` makes a QR code. `save` writes it to a path or to a file object you give it.

```python
import io
import segno

qr = segno.make_qr("https://example.org", error="m")
svg = io.BytesIO()
qr.save(svg, kind="svg", scale=4)
png = io.BytesIO()
qr.save(png, kind="png", scale=8, dark="#1f2937")
```

Use `make_qr`, not `make`. `make` picks a Micro QR code for short data, and many phone readers cannot read one.

The text writers (`txt`, `eps`, `xbm`, `xpm`) want a text stream, such as `io.StringIO`. The PDF and EPS writers stamp the date into the file, so their bytes differ between runs.

`segno.helpers` makes the common payloads: `make_wifi`, `make_vcard`, `make_mecard`, `make_geo`, `make_email` and `make_epc_qr`, a SEPA payment.

## Make a QR code with a logo

segno draws no logo. Paste one over the code's middle with Pillow.

Make the code with error correction H. A code at level H still reads with about 30% of it covered. A logo a quarter of the code's width covers about 6% of it, which leaves a wide margin.

```python
import io
import segno
from PIL import Image

qr = segno.make_qr("https://example.org", error="h")
img = qr.to_pil(scale=10).convert("RGBA")
side = img.width // 4
logo = Image.open("/data/logo.png").convert("RGBA").resize((side, side))
img.alpha_composite(logo, ((img.width - side) // 2, (img.height - side) // 2))
out = io.BytesIO()
img.save(out, format="PNG")
```

`to_pil` comes from qrcode-artistic, which segno finds through its plugin entry points. Grant the folder that holds the logo at `/data`.

`to_artistic` puts a code over a picture instead: a PNG, a JPEG, an animated GIF (frame by frame) or an SVG, which CairoSVG draws first.

```python
qr.to_artistic(background="/data/photo.jpg", target=out, kind="png", scale=8)
```

## Make a barcode

python-barcode writes SVG by default, with the digits under the bars.

```python
import io
import barcode

ean = barcode.get("ean13", "5901234123457")
svg = io.BytesIO()
ean.write(svg)
```

`barcode.PROVIDED_BARCODES` lists the names it takes: EAN, UPC, ISBN, ISSN, JAN, Code 39, Code 128, GS1-128, ITF, Codabar and PZN.

For a PNG with its digits, draw the SVG with CairoSVG.

```python
import cairosvg

png = cairosvg.svg2png(bytestring=svg.getvalue(), scale=3)
```

`ImageWriter` draws a PNG through Pillow, but without its text. The text needs Pillow's FreeType module, which the set lacks, so asking for it raises `ImportError`.

```python
from barcode.writer import ImageWriter

png = io.BytesIO()
barcode.get("ean13", "5901234123457", writer=ImageWriter()).write(png, options={"write_text": False})
```

In one line: segno makes the code, Pillow pastes the logo, error correction H keeps it readable, and python-barcode's SVG keeps its digits.
