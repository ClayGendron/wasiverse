"""Golden job: iCalendar files with icalendar.

Usage: calendars.py <data dir> <out dir> (both unused). `zoneinfo.reset_tzpath(to=[])` makes
native and guest alike read their zones from `tzdata`, never from a system zone folder. A calendar
with a fixed UID and DTSTAMP on every component holds a zoned event in Europe/Berlin, an all-day
event, a weekly recurrence with an exception date, and a to-do with an alarm; icalendar adds the
time zones it uses, writes the calendar, reads it back, walks its events and writes it as jCal.
dateutil expands the recurrence, and an event whose TZID is a Windows name reads back in its IANA
zone. Long output is printed as its length and SHA-256.
"""

import zoneinfo

zoneinfo.reset_tzpath(to=[])

import hashlib  # noqa: E402
import json  # noqa: E402
from datetime import UTC, date, datetime, timedelta  # noqa: E402
from importlib.metadata import version  # noqa: E402

from dateutil.rrule import rrulestr  # noqa: E402
from icalendar import Alarm, Calendar, Event, Todo  # noqa: E402

print("versions", f"icalendar={version('icalendar')}", f"tzdata={version('tzdata')}")

BERLIN = zoneinfo.ZoneInfo("Europe/Berlin")
STAMP = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def digest(data):
    if isinstance(data, str):
        data = data.encode()
    return f"{len(data)} {hashlib.sha256(data).hexdigest()[:16]}"


def stamped(component, uid):
    component.add("uid", uid)
    component.add("dtstamp", STAMP)
    return component


cal = Calendar()
cal.add("prodid", "-//wasi-python//calendars job//EN")
cal.add("version", "2.0")

meeting = stamped(Event(), "meeting@example.org")
meeting.add("summary", "Planning, with coffee; and notes")
meeting.add("dtstart", datetime(2026, 3, 27, 10, 0, tzinfo=BERLIN))
meeting.add("dtend", datetime(2026, 3, 27, 11, 30, tzinfo=BERLIN))
meeting.add("location", "Room 4, Berlin")
meeting.add("description", "A long line of text that the writer folds at seventy-five octets, " * 2)
cal.add_component(meeting)

holiday = stamped(Event(), "holiday@example.org")
holiday.add("summary", "Day off")
holiday.add("dtstart", date(2026, 5, 1))
holiday.add("dtend", date(2026, 5, 2))
cal.add_component(holiday)

weekly = stamped(Event(), "weekly@example.org")
weekly.add("summary", "Weekly sync")
weekly.add("dtstart", datetime(2026, 10, 5, 9, 0, tzinfo=BERLIN))
weekly.add("duration", timedelta(minutes=30))
weekly.add("rrule", {"freq": "weekly", "byday": ["mo", "th"], "count": 8})
weekly.add("exdate", datetime(2026, 10, 15, 9, 0, tzinfo=BERLIN))
cal.add_component(weekly)

todo = stamped(Todo(), "todo@example.org")
todo.add("summary", "Send the minutes")
todo.add("due", datetime(2026, 3, 28, 17, 0, tzinfo=BERLIN))
todo.add("priority", 1)
alarm = Alarm()
alarm.add("action", "DISPLAY")
alarm.add("description", "Minutes are due")
alarm.add("trigger", timedelta(hours=-2))
todo.add_component(alarm)
cal.add_component(todo)

cal.add_missing_timezones()
print("timezones", [str(tz["tzid"]) for tz in cal.walk("VTIMEZONE")])
text = cal.to_ical()
print("ical", digest(text))
for line in text.decode().splitlines()[:12]:
    print("|", line)

back = Calendar.from_ical(text)
for event in back.walk("VEVENT"):
    start = event.decoded("dtstart")
    print("event", event["uid"], event["summary"], repr(start), event.get("rrule"))
print("todo", [(str(t["summary"]), t.decoded("due").isoformat()) for t in back.walk("VTODO")])
print("alarm", [str(a.decoded("trigger")) for a in back.walk("VALARM")])
print("round trip", back.to_ical() == text)

jcal = back.to_jcal()
print("jcal", digest(json.dumps(jcal, sort_keys=True)))
print("jcal head", json.dumps(jcal[:2]))

again = back.walk("VEVENT")[2]
rule = rrulestr(again["rrule"].to_ical().decode(), dtstart=again.decoded("dtstart"), forceset=True)
for exdate in again["exdate"].dts:
    rule.exdate(exdate.dt)
print("occurrences", [d.isoformat() for d in rule])

WINDOWS = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//wasi-python//windows tzid//EN
BEGIN:VEVENT
UID:windows@example.org
DTSTAMP:20261201T090000Z
DTSTART;TZID=W. Europe Standard Time:20260710T140000
DTEND;TZID=W. Europe Standard Time:20260710T150000
SUMMARY:From Outlook
END:VEVENT
END:VCALENDAR
"""
outlook = Calendar.from_ical(WINDOWS).walk("VEVENT")[0]
start = outlook.decoded("dtstart")
print("windows", start.isoformat(), start.tzinfo, start.astimezone(UTC).isoformat())
