"""Golden job: spreadsheets read through python-calamine, compiled from Rust.

Usage: calamine_excel.py <data dir> <out dir> (both unused). Named `calamine_excel`, not
`python_calamine`, so the script's own folder on sys.path cannot hide the package. xlsxwriter
writes a workbook in memory with a fixed creation date: two sheets of strings, integers, floats,
booleans, dates, datetimes, times, an empty cell and a merged range. python-calamine reads its
sheet names, rows and merged ranges from bytes, and pandas reads it through its calamine engine.
A file that is no workbook raises python-calamine's own error. Each result is printed as its
length and SHA-256 and, when short, in full, so a change of one value shows on its own line."""

import datetime
import hashlib
import io
from importlib.metadata import version

import pandas as pd
import python_calamine
import xlsxwriter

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
for name in book.sheet_names:
    show(f"{name} rows", book.get_sheet_by_name(name).to_python)
show("merged merged", lambda: book.get_sheet_by_name("merged").merged_cell_ranges)

# 3. pandas through its calamine engine, on the same bytes
df = pd.read_excel(io.BytesIO(blob), sheet_name="cells", engine="calamine")
show("pandas calamine dtypes", lambda: [str(t) for t in df.dtypes])
show("pandas calamine csv", lambda: df.to_csv(index=False))

# 4. Not a workbook
show("not a workbook", lambda: python_calamine.load_workbook(io.BytesIO(b"not a workbook")))
