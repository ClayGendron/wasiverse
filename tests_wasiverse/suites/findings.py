"""How a check reports what it found: a count, a short digest of the exact set, and the first few
findings, so a log line tells two different failures apart at a glance."""

from __future__ import annotations

import re

from tests_wasiverse.suites import places

LINE_REF = re.compile(r":\d+(?=[:\s]|$)")


def digest(found: list[str]) -> str:
    """A short hash of the exact set of findings, line numbers left out, so an edit that only
    moves a finding within its file does not change it."""
    text = "\n".join(sorted(LINE_REF.sub("", f) for f in found))
    return places.sha256_bytes(text.encode())[:12]


def report(found: list[str], what: str = "findings") -> str:
    shown = "; ".join(found[:5]) + (f"; +{len(found) - 5} more" if len(found) > 5 else "")
    return f"{what}: {len(found)} finding(s), digest {digest(found)}: {shown}"


# The prefix of a class check's second line: every member its list gained and lost.
MOVED = "moved: "


def moved(found: list[str]) -> str:
    """Every `+id` and `-id` of a class's findings, none cut, or "" when there are none. The
    report's first line shows five findings, and the members come first, so without this line a
    log would name none of the tests a list needs."""
    moves = [f for f in found if f.startswith(("+", "-"))]
    return MOVED + "; ".join(moves) if moves else ""
