"""Golden job: spreadsheets read through python-calamine, compiled from Rust.

Usage: calamine_excel.py <data dir> <out dir>. Named `calamine_excel`, not `python_calamine`, so
the script's own folder on sys.path cannot hide the package. xlsxwriter writes a workbook in memory
with a fixed creation date: two sheets of strings, integers, floats, booleans, dates, datetimes,
times, an empty cell and a merged range. python-calamine reads it from bytes (its sheet names, its
sheets' metadata, each sheet's rows and merged ranges), pandas reads it through its calamine
engine with the dtypes it gives and through its openpyxl engine beside it, and a workbook openpyxl
writes is read the same way. A file that is no workbook raises python-calamine's own error, shown
by type. Each result is printed as its length and SHA-256 and, when short, in full, so a change of
one value shows on its own line. Both sides run python-calamine 0.10.0's code; every read names its
engine, so pandas' warning about its default engine is never raised.
"""

import datetime
import hashlib
import io
import sys
import tempfile
from importlib.metadata import version

import openpyxl
import pandas as pd
import python_calamine
import xlsxwriter

data_dir, out_dir = sys.argv[1], sys.argv[2]
names = ("python-calamine", "pandas", "openpyxl", "xlsxwriter")
print("versions", " ".join(f"{d}={version(d)}" for d in names))


def show(label, f):
    try:
        out = f()
    except Exception as e:
        print(label, "-> RAISES", type(e).__module__, type(e).__name__)
        return
    text = repr(out)
    digest = hashlib.sha256(text.encode()).hexdigest()
    print(label, "->", len(text), digest, text if len(text) <= 240 else "...")


# 1. xlsxwriter, in memory, with a fixed creation date: the same bytes every run
b = io.BytesIO()
wb = xlsxwriter.Workbook(b, {"in_memory": True})
wb.set_properties({"created": datetime.datetime(2026, 1, 1)})
date_format = wb.add_format({"num_format": "yyyy-mm-dd"})
datetime_format = wb.add_format({"num_format": "yyyy-mm-dd hh:mm:ss"})
time_format = wb.add_format({"num_format": "hh:mm:ss"})
ws = wb.add_worksheet("cells")
ws.write_row(0, 0, ["name", "count", "share", "kept", "day", "stamp", "clock"])
rows = [
    ("north", 3, 2.5, True, datetime.date(2026, 3, 1), (2026, 3, 1, 9, 30, 15), (9, 30, 15)),
    ("süd", -7, 1e-3, False, datetime.date(1999, 12, 31), (2000, 2, 29, 23, 59, 59), (0, 0, 1)),
    ("東", 2**40, -0.125, True, datetime.date(2026, 11, 15), (2026, 11, 15, 0, 0, 0), (12, 0, 0)),
]
for i, (name, count, share, kept, day, stamp, clock) in enumerate(rows, 1):
    ws.write_string(i, 0, name)
    ws.write_number(i, 1, count)
    ws.write_number(i, 2, share)
    ws.write_boolean(i, 3, kept)
    ws.write_datetime(i, 4, datetime.datetime.combine(day, datetime.time()), date_format)
    ws.write_datetime(i, 5, datetime.datetime(*stamp), datetime_format)
    ws.write_datetime(i, 6, datetime.time(*clock), time_format)
ws.write_string(4, 0, "gap")  # the rest of row 5 is empty
ws.write_number(4, 2, 0.0)
other = wb.add_worksheet("merged")
other.merge_range(0, 0, 1, 2, "a merged range")
other.write_row(2, 0, ["after", 1, None])
other.write_row(3, 0, [None, None, "last"])
wb.close()
blob = b.getvalue()

# 2. python-calamine alone, from bytes
book = python_calamine.load_workbook(io.BytesIO(blob))
show("sheet names", lambda: book.sheet_names)
show(
    "sheets metadata",
    lambda: [(m.name, repr(m.typ), repr(m.visible)) for m in book.sheets_metadata],
)
for name in book.sheet_names:
    sheet = book.get_sheet_by_name(name)
    show(f"{name} rows", sheet.to_python)
    show(f"{name} rows, empty area kept", lambda s=sheet: s.to_python(skip_empty_area=False))
    show(f"{name} size", lambda s=sheet: (s.height, s.width, s.start, s.end))
    show(f"{name} merged", lambda s=sheet: s.merged_cell_ranges)
show("first two rows", lambda: book.get_sheet_by_index(0).to_python(nrows=2))
show("iter rows", lambda: list(book.get_sheet_by_index(0).iter_rows()))
show("missing sheet", lambda: book.get_sheet_by_name("none"))

# 3. pandas through its calamine engine, then its openpyxl engine, on the same bytes
for engine in ("calamine", "openpyxl"):
    df = pd.read_excel(io.BytesIO(blob), sheet_name="cells", engine=engine)
    show(f"pandas {engine} dtypes", lambda df=df: [str(t) for t in df.dtypes])
    show(f"pandas {engine} csv", lambda df=df: df.to_csv(index=False))
show(
    "pandas calamine merged",
    lambda: pd.read_excel(io.BytesIO(blob), sheet_name="merged", engine="calamine").to_csv(),
)
with pd.ExcelFile(io.BytesIO(blob), engine="calamine") as xf:
    show("pandas ExcelFile sheets", lambda: xf.sheet_names)

# 4. A workbook openpyxl writes, through tempfile pointed at the writable data folder
tempfile.tempdir = data_dir
wb2 = openpyxl.Workbook()
wb2.active.title = "t"
wb2.active.append(["a", 1, 2.5, True])
wb2.active.append(["b", None, -1.0, False])
wb2.active.append([datetime.datetime(2026, 1, 2, 3, 4, 5), "x", 0, None])
saved = io.BytesIO()
wb2.save(saved)
written = python_calamine.load_workbook(io.BytesIO(saved.getvalue()))
show("openpyxl's workbook rows", lambda: written.get_sheet_by_name("t").to_python())
show(
    "openpyxl's workbook, pandas calamine",
    lambda: pd.read_excel(io.BytesIO(saved.getvalue()), engine="calamine").to_csv(index=False),
)

# 5. Not a workbook
show("not a workbook", lambda: python_calamine.load_workbook(io.BytesIO(b"not a workbook")))
show("empty bytes", lambda: python_calamine.load_workbook(io.BytesIO(b"")))
