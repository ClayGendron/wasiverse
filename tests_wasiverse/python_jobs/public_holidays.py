"""Golden job: public and market holidays with holidays.

Usage: public_holidays.py <data dir> <out dir> (both unused). holidays lists the United States'
holidays with their observed days, Bavaria's in German, American English and Ukrainian, Thailand's
from its lunisolar calendar, and Saudi Arabia's and China's from the Islamic and Chinese calendars,
each for 2025 to 2027, and the New York Stock Exchange's; Ukraine's in Ukrainian and English for
2021, since under martial law it has none from 2022; it counts the countries it supports and those
it translates; it finds holidays by name and by date; pandas skips the United States' holidays as
business days; and the iCalendar exporter writes Germany's, its time stamp removed, since it is
the clock's. The run's environment names no language, so an entity with no `language=` uses its
own. Long output is printed as its length and SHA-256.
"""

import hashlib
from datetime import date
from importlib.metadata import version

import holidays
import pandas as pd
from holidays.ical import ICalExporter

print("versions", f"holidays={version('holidays')}", f"pandas={pd.__version__}")

YEARS = range(2025, 2028)


def digest(data):
    if isinstance(data, str):
        data = data.encode()
    return f"{len(data)} {hashlib.sha256(data).hexdigest()[:16]}"


def listing(name, days):
    rows = "\n".join(f"{d.isoformat()} {n}" for d, n in sorted(days.items()))
    print(name, len(days), digest(rows))


us = holidays.US(years=YEARS)
listing("us", us)
for day, name in sorted(holidays.US(years=2026).items()):
    print("us-2026", day.isoformat(), name)
for language in ("de", "en_US", "uk"):
    bavaria = holidays.country_holidays("DE", subdiv="BY", years=YEARS, language=language)
    listing(f"de-by-{language}", bavaria)
    print(f"de-by-{language}", bavaria.get(date(2026, 1, 1)), "|", bavaria.get(date(2026, 1, 6)))
for language in ("uk", "en_US"):
    ukraine = holidays.UA(years=2021, language=language)
    listing(f"ua-{language}", ukraine)
    print(f"ua-{language}", ukraine.get(date(2021, 1, 1)), "|", ukraine.get(date(2021, 8, 24)))
thailand = holidays.TH(years=YEARS)
listing("th", thailand)
for day, name in sorted(holidays.TH(years=2026, language="en_US").items())[:8]:
    print("th-2026", day.isoformat(), name)
for code in ("SA", "CN"):
    entity = holidays.country_holidays(code, years=YEARS, language="en_US")
    listing(code.lower(), entity)
    for day, name in sorted(holidays.country_holidays(code, years=2026).items())[:4]:
        print(f"{code.lower()}-2026", day.isoformat(), name)
nyse = holidays.financial_holidays("NYSE", years=YEARS)
listing("nyse", nyse)

supported = holidays.list_supported_countries()
localized = holidays.list_localized_countries()
print("supported", len(supported), "localized", len(localized))
print("financial", sorted(holidays.list_supported_financial()))

print("named", [d.isoformat() for d in sorted(us.get_named("Christmas"))])
print("in", date(2026, 7, 4) in us, "2026-07-04" in us, date(2026, 7, 6) in us)
observed = holidays.US(years=2027)
print("observed", [f"{d.isoformat()} {n}" for d, n in sorted(observed.items()) if "observed" in n])
plain = holidays.US(years=2027, observed=False)
print("not observed", len(observed), len(plain))

business = pd.offsets.CustomBusinessDay(holidays=list(holidays.US(years=2026)))
days = pd.date_range("2026-11-20", "2026-12-31", freq=business)
print("business days", len(days), [d.strftime("%m-%d") for d in days[3:8]])

ics = ICalExporter(holidays.DE(years=2026, language="en_US"), show_language=True).generate()
lines = [line for line in ics.splitlines() if not line.startswith("DTSTAMP")]
print("ics", len(lines), digest("\n".join(lines)))
for line in lines[:12]:
    print("|", line)
