"""Golden job: QR codes with segno and qrcode-artistic.

Usage: qr_codes.py <data dir> <out dir> (both unused). segno makes a QR code at each error level
and a Micro QR code, and splits a long text into a structured-append sequence; it writes SVG,
text, a data URI, EPS (its creation date removed, since segno stamps it from the clock) and PNG,
which Pillow reads back; and it makes the Wi-Fi, vCard, MeCard, geo, e-mail and EPC payment codes.
No PDF or TeX output is written, since both stamp the date. qrcode-artistic, found through segno's
plugin entry points, gives the Pillow image, which takes a logo pasted over its middle, and puts
a code over an animated GIF made here, frame by frame. Long output is printed as its length and
SHA-256; an image as its mode, size and the SHA-256 of its pixels.
"""

import hashlib
import io
from importlib.metadata import entry_points, version

import segno
from PIL import Image, ImageDraw
from segno import helpers

print("versions", f"segno={version('segno')}", f"qrcode-artistic={version('qrcode-artistic')}")


def digest(data):
    if isinstance(data, str):
        data = data.encode()
    return f"{len(data)} {hashlib.sha256(data).hexdigest()[:16]}"


def image(img):
    return f"{img.mode} {img.size} {hashlib.sha256(img.tobytes()).hexdigest()[:16]}"


def show(name, qr):
    print(name, qr.designator, qr.version, qr.error, qr.mask, qr.mode, qr.symbol_size())


# The writers that write text want a text stream; the rest write bytes.
TEXT_KINDS = ("txt", "eps", "xbm", "xpm")


def written(qr, kind, **options):
    out = io.StringIO() if kind in TEXT_KINDS else io.BytesIO()
    qr.save(out, kind=kind, **options)
    return out.getvalue()


for error in "lmqh":
    qr = segno.make_qr("https://example.org/wasi-python", error=error, boost_error=False)
    show(f"qr-{error}", qr)
    print("matrix", digest("\n".join("".join(str(m) for m in row) for row in qr.matrix)))
qr = segno.make_qr("HELLO WORLD", error="q")
show("hello", qr)
for row in qr.matrix:
    print("".join("#" if m else "." for m in row))
micro = segno.make_micro("12345")
show("micro", micro)
print("micro matrix", digest("\n".join("".join(str(m) for m in row) for row in micro.matrix)))
words = " ".join(["The quick brown fox jumps over the lazy dog."] * 6)
sequence = segno.make_sequence(words, symbol_count=3)
print("sequence", len(sequence), [q.designator for q in sequence])

qr = segno.make_qr("Fuel, not seconds.", error="m")
print("svg", digest(written(qr, "svg", scale=4, dark="darkblue", light=None)))
print("svg-inline", digest(written(qr, "svg", xmldecl=False, svgns=False, nl=False)))
print("txt", digest(written(qr, "txt")))
print("data-uri", digest(qr.svg_data_uri(scale=2)))
print("png-uri", qr.png_data_uri(scale=2)[:22])
for kind in ("pam", "pbm", "ppm", "xbm", "xpm"):
    print(kind, digest(written(qr, kind, scale=2)))
eps = written(qr, "eps", scale=3).splitlines()
print("eps", digest("\n".join(line for line in eps if not line.startswith("%%CreationDate"))))
png = written(qr, "png", scale=5, dark="#336699", light="#ffffcc")
print("png", image(Image.open(io.BytesIO(png))))

print("wifi", digest(helpers.make_wifi_data(ssid="Sandbox", password="secret;!", security="WPA")))
show("wifi", helpers.make_wifi(ssid="Sandbox", password="secret;!", security="WPA"))
vcard = helpers.make_vcard_data(
    "Doe;Jane", "Jane Doe", email="jane@example.org", phone="+49 30 1234", url="https://example.org"
)
print("vcard", vcard.replace("\r\n", " | "))
show("vcard", helpers.make_vcard("Doe;Jane", "Jane Doe", email="jane@example.org"))
print("mecard", helpers.make_mecard_data("Doe,Jane", email="jane@example.org", phone="+4930"))
show("geo", helpers.make_geo(52.5163, 13.3777))
print("email", helpers.make_make_email_data("jane@example.org", subject="Hi", body="Ça va?"))
epc = helpers.make_epc_qr(
    name="Wasi Python e.V.", iban="DE89370400440532013000", amount=12.3, text="Donation"
)
show("epc", epc)

plugins = sorted(e.name for e in entry_points(group="segno.plugin.converter"))
print("plugins", plugins)
qr = segno.make_qr("https://example.org/logo", error="h")
show("logo", qr)
img = qr.to_pil(scale=8, dark="#1f2937").convert("RGBA")
side = img.width // 4
logo = Image.new("RGBA", (side, side), (0, 0, 0, 0))
draw = ImageDraw.Draw(logo)
draw.rounded_rectangle((0, 0, side - 1, side - 1), radius=side // 5, fill="white")
draw.ellipse((side // 6, side // 6, side - side // 6, side - side // 6), fill="#f97316")
img.alpha_composite(logo, ((img.width - side) // 2, (img.height - side) // 2))
print("logo-image", image(img))

frames = []
for colour in ("red", "green", "blue", "orange"):
    frame = Image.new("RGB", (64, 64), colour)
    ImageDraw.Draw(frame).rectangle((16, 16, 47, 47), fill="white")
    frames.append(frame)
gif = io.BytesIO()
frames[0].save(gif, format="GIF", save_all=True, append_images=frames[1:], duration=80, loop=0)
gif.seek(0)
out = io.BytesIO()
qr = segno.make_qr("Animated", error="h")
qr.to_artistic(background=gif, target=out, kind="gif", scale=4)
out.seek(0)
art = Image.open(out)
print("artistic", art.format, art.n_frames, art.info.get("duration"), art.info.get("loop"))
for index in range(art.n_frames):
    art.seek(index)
    print("frame", index, image(art.convert("RGB")))
