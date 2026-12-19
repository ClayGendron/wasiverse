"""Golden job: interactive Vega-Lite charts with altair.

Usage: vega_charts.py <data dir> <out dir>. It writes one HTML page and one JSON file to the out
dir; everything else is built in memory from small pandas frames made here. altair turns each
chart into a Vega-Lite spec, a JSON document a browser renders with Vega; the job prints each
spec as sorted JSON, and `to_json`, `to_html` and `save` as length and SHA-256.

- a bar chart with tooltips;
- a line and point chart over dates with an interval selection on its x axis that filters a second
  view's bars, the two joined side by side with `|`;
- a faceted scatter chart, one column per group;
- an aggregate transform and a window transform (a running total);
- a time unit on dates (the month of each day);
- a `Chart.from_dict` round trip compared with the chart it came from;
- the first line of the `SchemaValidationError` a bad `bin` raises.

Chart and parameter names are hashes of their specs, so the output is the same on every run. A
PNG, SVG or PDF needs vl-convert-python, which is not installed, and altair's datasets need the
network; the job calls neither.
"""

import hashlib
import io
import json
import os
import sys
from importlib.metadata import version

import altair as alt
import pandas as pd

print(
    "versions",
    f"altair={version('altair')}",
    f"jsonschema={version('jsonschema')}",
    f"narwhals={version('narwhals')}",
)
print("vega-lite schema", alt.SCHEMA_VERSION, alt.SCHEMA_URL)
out_dir = sys.argv[2]


def digest(text):
    data = text.encode() if isinstance(text, str) else text
    return f"{len(data)} {hashlib.sha256(data).hexdigest()[:16]}"


def show(label, chart):
    spec = chart.to_dict()
    text = json.dumps(spec, sort_keys=True)
    print(label, "keys", sorted(spec))
    print(label, "spec", digest(text))
    print(label, "json", digest(chart.to_json()))
    print(label, "html", digest(chart.to_html()))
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
spec = show("bar", bar)
print("bar mark", spec["mark"], "encoding", sorted(spec["encoding"]))

brush = alt.selection_interval(encodings=["x"])
line = (
    alt.Chart(days)
    .mark_line(point=True)
    .encode(x="date:T", y="value:Q")
    .add_params(brush)
    .properties(width=300)
)
filtered = alt.Chart(days).mark_bar().encode(x="kind:N", y="mean(value):Q").transform_filter(brush)
linked = line | filtered
spec = show("linked", linked)
print("linked params", [p["name"] for p in spec["params"]], "views", len(spec["hconcat"]))
print("linked filter", json.dumps(spec["hconcat"][1]["transform"], sort_keys=True))

facet = (
    alt.Chart(days)
    .mark_point()
    .encode(x="date:T", y="value:Q", color="kind:N")
    .facet(column="kind:N")
)
spec = show("facet", facet)
print("facet", json.dumps(spec["facet"], sort_keys=True))

window = (
    alt.Chart(sales)
    .transform_aggregate(total="sum(sales)", groupby=["quarter"])
    .transform_window(running="sum(total)", sort=[{"field": "quarter"}])
    .mark_line()
    .encode(x="quarter:O", y="running:Q")
)
spec = show("window", window)
print("window transforms", json.dumps(spec["transform"], sort_keys=True))

months = (
    alt.Chart(days).mark_bar().encode(x=alt.X("month(date):O", title="month"), y="sum(value):Q")
)
spec = show("months", months)
print("months x", json.dumps(spec["encoding"]["x"], sort_keys=True))

again = alt.Chart.from_dict(bar.to_dict())
print("from_dict", type(again).__name__, again.to_dict() == bar.to_dict())

bad = alt.Chart(sales).mark_bar().encode(x=alt.X("sales:Q", bin="ten"), y="count()")
try:
    bad.to_dict()
    print("bad bin accepted")
except alt.utils.schemapi.SchemaValidationError as e:
    print("bad bin", type(e).__name__, str(e).strip().splitlines()[0])

page = io.StringIO()
linked.save(page, format="html")
print("save html", digest(page.getvalue()))
print("save html cdn", "cdn.jsdelivr.net/npm/vega-lite@" in page.getvalue())
data = io.StringIO()
linked.save(data, format="json")
print("save json", digest(data.getvalue()))
bar.save(os.path.join(out_dir, "bar.html"))
bar.save(os.path.join(out_dir, "bar.json"))
