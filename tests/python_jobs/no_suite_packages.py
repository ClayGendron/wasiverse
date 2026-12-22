"""Golden job: the libraries that no upstream suite in the sandbox checks.

Usage: no_suite_packages.py <data dir> <out dir> (the out dir stays empty). Each function uses one
library and first prints the versions it ran. Long output is printed as its length and SHA-256.
No value is drawn from the clock: documents get a fixed date, and random ids are numbered before
a page is hashed. Faker is seeded, and qrcode-artistic is here because its sdist leaves out the
pictures its own background tests draw on.
"""

import csv
import datetime
import hashlib
import io
import json
import os
import pickle
import re
import sys
from importlib.metadata import entry_points, version

import altair as alt
import branca
import faker
import folium
import holidays
import markdown_it
import matplotlib
import mdurl
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import plotly.io as pio
import pygments
import pypdf
import pytz
import segno
import xyzservices.providers as xyz
from branca.colormap import LinearColormap
from branca.utilities import color_brewer
from folium import plugins
from fpdf import FPDF
from fpdf.fonts import FontFace
from PIL import Image, ImageDraw
from pygments.formatters import HtmlFormatter
from pygments.lexers import PythonLexer, guess_lexer
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.pretty import Pretty
from rich.syntax import Syntax
from rich.table import Table
from rich.tree import Tree

data_dir = sys.argv[1]


def versions(*names):
    print("versions", *(f"{name}={version(name)}" for name in names))


def digest(data):
    data = data.encode() if isinstance(data, str) else bytes(data)
    return f"{len(data)} {hashlib.sha256(data).hexdigest()[:16]}"


def fake_data():
    versions("faker")
    faker.Faker.seed(4321)
    fake = faker.Faker("en_US")
    values = [fake.name(), fake.address().replace("\n", " | "), fake.email(), fake.user_name()]
    values += [
        fake.pydict(nb_elements=4, value_types=[str, int, float]),
        fake.date_between_dates(
            date_start=datetime.date(2020, 1, 1), date_end=datetime.date(2025, 12, 31)
        ).isoformat(),
        fake.city(),
        fake.phone_number(),
    ]
    print("en_US", values)
    # A listing the zip served short shows in the count.
    locales = faker.config.AVAILABLE_LOCALES
    print("locales", len(locales), locales[:5])


# fpdf2 deflates embedded fonts and images, and a deflated stream's bytes depend on the zlib that
# wrote it. So only the letter, in core fonts and uncompressed, is printed as whole bytes. The
# report is read back by pypdf: its text, outline and decoded streams.
WHEN = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)
DEJAVU = os.path.join(matplotlib.get_data_path(), "fonts", "ttf", "DejaVuSans.ttf")
SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80" viewBox="0 0 120 80">
<rect x="4" y="4" width="112" height="72" rx="8" fill="#e0ecf8" stroke="#1f4e79" stroke-width="2"/>
<circle cx="40" cy="40" r="22" fill="#f4b183"/>
<path d="M70 60 L90 20 L110 60 Z" fill="#a9d18e" stroke="#385723"/>
<text x="10" y="74" font-size="9" fill="#1f4e79">svg</text>
</svg>"""


def picture(fmt):
    image = Image.new("RGB", (64, 48), "white")
    draw = ImageDraw.Draw(image)
    for i in range(0, 64, 8):
        draw.rectangle((i, 0, i + 3, 47), fill=(i * 4, 120, 255 - i * 4))
    draw.ellipse((16, 8, 48, 40), outline=(20, 20, 20), width=3)
    buf = io.BytesIO()
    image.save(buf, format=fmt)
    return buf.getvalue()


def letter():
    pdf = FPDF()
    pdf.set_creation_date(WHEN)
    pdf.set_compression(False)
    pdf.set_title("A letter")
    pdf.set_author("wasiverse")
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


def report():
    pdf = Report()
    pdf.set_creation_date(WHEN)
    pdf.set_compression(False)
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


def pdf_documents():
    versions("fpdf2", "pypdf", "pillow", "fonttools")
    print("letter uncompressed bytes", digest(letter().output()))
    reader = pypdf.PdfReader(io.BytesIO(bytes(report().output())))
    label = "report uncompressed"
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


# plotly's JSON goes through the standard library's json, so no orjson can change the bytes, and
# the fragment has a fixed div_id, since plotly otherwise draws a random one.
def plotly_figures():
    versions("plotly")
    with open(os.path.join(data_dir, "sales.csv"), newline="") as f:
        rows = list(csv.DictReader(f))
    print("rows", len(rows), sorted(rows[0]))
    key, value = sorted(rows[0])[0], sorted(rows[0])[-1]
    fig = go.Figure(
        go.Bar(x=[r[key] for r in rows], y=[r[value] for r in rows], name="sales"),
        layout=go.Layout(title="Sales", template="plotly_white"),
    )
    fig.add_trace(go.Scatter(x=[r[key] for r in rows], y=[r[value] for r in rows], mode="lines"))
    print("figure json", digest(fig.to_json(engine="json")))

    iris = px.data.iris()
    print("iris", iris.shape, list(iris.columns))
    scatter = px.scatter(iris, x="sepal_width", y="sepal_length", color="species", trendline=None)
    print("scatter json", digest(scatter.to_json(engine="json")))
    geo = px.data.election_geojson()
    print("election geojson", geo["type"], len(geo["features"]), sorted(geo["features"][0]))
    fragment = pio.to_html(scatter, include_plotlyjs=False, full_html=False, div_id="iris")
    print("fragment", digest(fragment))


def public_holidays():
    print("versions", f"holidays={version('holidays')}", f"pandas={pd.__version__}")
    years = range(2025, 2028)

    def listing(name, days):
        rows = "\n".join(f"{d.isoformat()} {n}" for d, n in sorted(days.items()))
        print(name, len(days), digest(rows))

    listing("us", holidays.US(years=years))
    listing("th", holidays.TH(years=years))  # from the lunisolar calendar
    listing("cn", holidays.country_holidays("CN", years=years, language="en_US"))
    supported = holidays.list_supported_countries()
    localized = holidays.list_localized_countries()
    print("supported", len(supported), "localized", len(localized))


def qr_codes():
    versions("segno", "qrcode-artistic")

    def image(img):
        return f"{img.mode} {img.size} {hashlib.sha256(img.tobytes()).hexdigest()[:16]}"

    # qrcode-artistic is found through segno's plugin entry points.
    print("plugins", sorted(e.name for e in entry_points(group="segno.plugin.converter")))
    qr = segno.make_qr("https://example.org/logo", error="h")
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
    segno.make_qr("Animated", error="h").to_artistic(
        background=gif, target=out, kind="gif", scale=4
    )
    out.seek(0)
    art = Image.open(out)
    print("artistic", art.format, art.n_frames, art.info.get("duration"), art.info.get("loop"))
    for index in range(art.n_frames):
        art.seek(index)
        print("frame", index, image(art.convert("RGB")))


CODE = 'def area(r):\n    """A circle\'s area."""\n    return 3.14159 * r ** 2\n'
TEXT = (
    "# Notes\n\nSome *emphasis*, some **strong**, `code` and a [link](https://example.org/a b).\n\n"
    "- one\n- two\n\n```python\nprint('hi')\n```\n"
)


def terminal_text():
    versions("rich", "markdown-it-py", "mdurl", "pygments")
    # Width, colour system and terminal are fixed, and no environment is read.
    console = Console(
        record=True,
        width=80,
        force_terminal=True,
        color_system="truecolor",
        file=io.StringIO(),
        _environ={},
    )
    table = Table(title="Sales")
    for column in ("Region", "Units", "Price"):
        table.add_column(column, justify="right" if column != "Region" else "left")
    for row in (("North", "120", "9.50"), ("South", "85", "10.25"), ("Éast–wést", "7", "1,000.00")):
        table.add_row(*row)
    console.print(table)
    console.print(Panel("A panel's [bold red]markup[/] and text", title="Panel", subtitle="end"))
    tree = Tree("root")
    branch = tree.add("branch")
    branch.add("leaf one")
    branch.add("[italic]leaf two[/]")
    tree.add("another")
    console.print(tree)
    console.print(Markdown(TEXT))
    console.print(Syntax(CODE, "python", line_numbers=True, theme="monokai"))
    console.print(
        Pretty({"numbers": [1, 2.5, 3j], "nested": {"a": (None, True)}, "text": "wide ✓"})
    )
    print("rich ansi", digest(console.file.getvalue()))
    print("rich svg", digest(console.export_svg(unique_id="job")))

    md = markdown_it.MarkdownIt("commonmark")
    print("markdown html", digest(md.render(TEXT)))
    print("markdown tokens", [t.type for t in md.parse(TEXT)])

    url = mdurl.parse("https://user@example.org:8080/a path/ü?q=1#frag")
    print("mdurl", url.protocol, url.hostname, url.port, url.pathname, url.search, url.hash)
    print("mdurl encode", mdurl.encode("/a path/ü?q=%zz"), mdurl.decode("/a%20path/%C3%BC"))
    print("mdurl format", mdurl.format(url))

    print("pygments html", digest(pygments.highlight(CODE, PythonLexer(), HtmlFormatter())))
    lexer = guess_lexer("#!/usr/bin/env python\nimport sys\nprint(sys.argv)\n")
    print("pygments guess", lexer.name)


def time_zones():
    versions("pytz", "pandas")

    def show(dt):
        return f"{dt.isoformat()} {dt.tzname()} {dt.utcoffset()} {dt.dst()}"

    paris = pytz.timezone("Europe/Paris")
    new_york = pytz.timezone("America/New_York")
    lord_howe = pytz.timezone("Australia/Lord_Howe")  # its summer time is half an hour
    changes = (
        (paris, datetime.datetime(2026, 10, 25, 2, 30)),
        (lord_howe, datetime.datetime(2026, 4, 5, 1, 45)),
    )
    for zone, naive in changes:
        for is_dst in (True, False):
            local = zone.localize(naive, is_dst=is_dst)
            later = zone.normalize(local + datetime.timedelta(hours=1))
            print(zone.zone, is_dst, show(local), "->", show(later))
    naive = datetime.datetime(2026, 10, 25, 2, 30)
    try:
        paris.localize(naive, is_dst=None)
    except pytz.exceptions.InvalidTimeError as e:
        print("refused", naive.isoformat(), type(e).__name__, e)
    print("zones", len(pytz.all_timezones), len(pytz.common_timezones))
    noon = paris.localize(datetime.datetime(2026, 7, 1, 12))
    again = pickle.loads(pickle.dumps(noon))
    assert again == noon and again.tzinfo is noon.tzinfo
    # pandas takes a pytz zone for a Timestamp and converts it.
    stamp = pd.Timestamp("2026-07-01 12:00", tz=paris)
    print("pandas", stamp.isoformat(), stamp.tz_convert(new_york).isoformat())
    index = pd.date_range("2026-03-28", periods=4, freq="D", tz=paris)
    print("range", [t.isoformat() for t in index], str(index.tz))


# Chart names are hashes of their specs, so the output is the same on every run.
def vega_charts():
    versions("altair", "jsonschema", "narwhals")
    print("vega-lite schema", alt.SCHEMA_VERSION, alt.SCHEMA_URL)

    def show(label, chart):
        spec = chart.to_dict()
        print(label, "spec", digest(json.dumps(spec, sort_keys=True)))
        return spec

    sales = pd.DataFrame(
        {
            "region": ["north", "south", "east", "west", "north", "south", "east", "west"],
            "quarter": ["Q1", "Q1", "Q1", "Q1", "Q2", "Q2", "Q2", "Q2"],
            "sales": [120, 95, 143, 88, 131, 102, 150, 79],
        }
    )
    days = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=60, freq="D"),
            "value": [((i * 37) % 23) + i / 4 for i in range(60)],
            "kind": ["a" if i % 3 else "b" for i in range(60)],
        }
    )
    bar = (
        alt.Chart(sales)
        .mark_bar()
        .encode(
            x=alt.X("region:N", sort="-y"),
            y=alt.Y("sum(sales):Q", title="sales"),
            color="quarter:N",
            tooltip=["region", "quarter", "sales"],
        )
        .properties(title="Sales by region", width=240)
    )
    show("bar", bar)
    print("bar html", digest(bar.to_html()))

    brush = alt.selection_interval(encodings=["x"])
    line = (
        alt.Chart(days)
        .mark_line(point=True)
        .encode(x="date:T", y="value:Q")
        .add_params(brush)
        .properties(width=300)
    )
    filtered = (
        alt.Chart(days).mark_bar().encode(x="kind:N", y="mean(value):Q").transform_filter(brush)
    )
    spec = show("linked", line | filtered)
    print("linked filter", json.dumps(spec["hconcat"][1]["transform"], sort_keys=True))

    bad = alt.Chart(sales).mark_bar().encode(x=alt.X("sales:Q", bin="ten"), y="count()")
    try:
        bad.to_dict()
        print("bad bin accepted")
    except alt.utils.schemapi.SchemaValidationError as e:
        print("bad bin", type(e).__name__, str(e).strip().splitlines()[0])


# folium gives each element a random id, replaced by a numbered token before the page is hashed.
# Nothing is fetched: the page loads Leaflet only when a browser opens it.
def web_maps():
    print(
        "versions",
        f"folium={version('folium')}",
        f"branca={version('branca')}",
        f"xyzservices={version('xyzservices')}",
        branca.__version__,
    )

    def square(x, y, name):
        ring = [[x, y], [x + 1, y], [x + 1, y + 1], [x, y + 1], [x, y]]
        return {
            "type": "Feature",
            "id": name,
            "properties": {"name": name},
            "geometry": {"type": "Polygon", "coordinates": [ring]},
        }

    shapes = {"type": "FeatureCollection", "features": [square(2, 48, "a"), square(3, 48, "b")]}
    frame = pd.DataFrame({"name": ["a", "b"], "value": [3.0, 7.5]})
    m = folium.Map(location=[48.85, 2.35], zoom_start=6, tiles="OpenStreetMap")
    folium.Marker([48.85, 2.35], popup="Paris", tooltip="a marker").add_to(m)
    folium.CircleMarker([45.76, 4.84], radius=8, color="crimson", fill=True).add_to(m)
    folium.GeoJson(shapes, name="squares", tooltip=folium.GeoJsonTooltip(["name"])).add_to(m)
    folium.Choropleth(
        geo_data=shapes,
        data=frame,
        columns=["name", "value"],
        key_on="feature.id",
        fill_color="YlGn",
        legend_name="value",
        name="choropleth",
    ).add_to(m)
    scale = LinearColormap(["green", "yellow", "red"], vmin=0, vmax=10, caption="scale")
    scale.add_to(m)
    cluster = plugins.MarkerCluster(name="cluster").add_to(m)
    for lat, lon in ((43.30, 5.37), (43.60, 1.44), (44.84, -0.58)):
        folium.Marker([lat, lon]).add_to(cluster)
    folium.LayerControl().add_to(m)

    seen = {}
    page = re.sub(
        r"[0-9a-f]{32}", lambda u: seen.setdefault(u[0], f"ID{len(seen)}"), m.get_root().render()
    )
    print("page", digest(page), "ids", len(seen))
    print("scale", scale(2.5), scale(7.5), len(scale.to_step(5).colors))
    print("brewer", color_brewer("YlGn", 6))
    print("tiles", xyz.CartoDB.Positron.build_url(), len(xyz.flatten()))


fake_data()
pdf_documents()
plotly_figures()
public_holidays()
qr_codes()
terminal_text()
time_zones()
vega_charts()
web_maps()
