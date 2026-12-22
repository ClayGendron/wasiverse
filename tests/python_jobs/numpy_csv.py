"""Golden job: numpy and pandas. Usage: numpy_csv.py <data dir> <out dir>. Runs
natively (the oracle) and in the guest; its output must be byte-identical in both.

It reads a CSV with numpy's own loader, groups by region, writes a summary, and touches linalg and
fft. It draws from both numpy.random APIs, seeded: `Generator.poisson` once trapped on a symbol
clash that only a static link creates. Integer draws name int64, because the platform's default
integer is 32-bit. pandas reads the same CSV, groups it and a seeded synthetic frame, and reads
time zones from the tzdata package: `zoneinfo.reset_tzpath(to=[])` keeps both sides from a system
zone folder.
"""

import os
import sys
import zoneinfo

zoneinfo.reset_tzpath(to=[])

import dateutil  # noqa: E402
import dateutil.parser  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import six  # noqa: E402
import tzdata  # noqa: E402


def f(x):
    return format(round(float(x), 9) + 0.0, ".9g")


def fl(xs):
    return [f(x) for x in xs]


data_dir, out_dir = sys.argv[1], sys.argv[2]
print(
    f"versions python={sys.version_info[0]}.{sys.version_info[1]} numpy={np.__version__}"
    f" pandas={pd.__version__} python-dateutil={dateutil.__version__}"
    f" tzdata={tzdata.__version__} six={six.__version__}"
)
path = os.path.join(data_dir, "sales.csv")
values = np.loadtxt(path, delimiter=",", skiprows=1, usecols=(1, 2))
regions = np.loadtxt(path, delimiter=",", skiprows=1, usecols=(0,), dtype=str)
names = sorted(set(regions.tolist()))
print("rows", values.shape[0], "regions", names)
rows = []
for r in names:
    s = values[regions == r, 1]
    rows.append((s.sum(), s.mean(), s.max(), np.median(s), s.std()))
    print(r, *(f(x) for x in rows[-1]))
np.savetxt(
    os.path.join(out_dir, "summary.csv"),
    np.array(rows),
    delimiter=",",
    header="sum,mean,max,median,std",
    comments="",
    fmt="%.9g",
)
a = np.array([[4.0, 1.0], [2.0, 3.0]])
print("det", f(np.linalg.det(a)), "inv", [f(x) for x in np.linalg.inv(a).ravel()])
print("fft", [f(abs(x)) for x in np.fft.fft(np.arange(8.0))])
print("cumsum", np.cumsum(np.arange(10, dtype=np.int64)).tolist())

# numpy.random, both APIs
g = np.random.Generator(np.random.PCG64(12345))
print("g.random", fl(g.random(4)))
print("g.normal", fl(g.normal(size=4)))
print("g.integers", g.integers(0, 1000, 5, dtype=np.int64).tolist())
print("g.poisson", g.poisson(3.0, 5).tolist())
print("g.choice", g.choice(10, 4, replace=False).tolist())
print("g.multinomial", g.multinomial(20, [0.2, 0.3, 0.5]).tolist())
np.random.seed(12345)
print("l.rand", fl(np.random.rand(4)))
print("l.normal", fl(np.random.normal(size=4)))
print("l.binomial", [int(x) for x in np.random.binomial(10, 0.5, 5)])
print("l.randint", np.random.randint(0, 1000, 5, dtype=np.int64).tolist())
print("l.poisson", [int(x) for x in np.random.poisson(2.0, 5)])
print("l.multinomial", [int(x) for x in np.random.multinomial(20, [0.2, 0.3, 0.5])])

# pandas over the same CSV
df = pd.read_csv(path)
summary = df.groupby("region")["sales"].agg(["sum", "mean", "max", "count"])
print("rows", len(df), "regions", list(summary.index))
print(summary.round(6).to_string())
rng = np.random.default_rng(0)
n = 20_000
big = pd.DataFrame({"k": rng.integers(0, 50, n, dtype=np.int64), "v": rng.random(n)})
groups = big.groupby("k")["v"].agg(["sum", "mean", "max", "count"])
print("groups", len(groups), "total", f(groups["sum"].sum()), "rows", int(groups["count"].sum()))
print("dateutil", dateutil.parser.parse("2026-10-16T12:00:00+02:00").isoformat())

# time zones from tzdata
paris = pd.Timestamp("2026-07-01 12:00", tz="Europe/Paris")
print("paris", paris.isoformat(), paris.utcoffset())
tokyo = pd.date_range("2026-03-01", periods=2, freq="D", tz="Asia/Tokyo")
print("tokyo", [t.strftime("%Y-%m-%d %z") for t in tokyo])
print("utc", paris.tz_convert("UTC").isoformat())
