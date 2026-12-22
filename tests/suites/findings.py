"""How a check reports what it found: a count, a short digest of the exact set, and the first few
findings, so a log line tells two different failures apart at a glance."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from tests.suites import places

LINE_REF = re.compile(r":\d+(?=[:\s]|$)")


@dataclass
class Check:
    kind: str
    name: str
    ok: bool
    detail: str = ""
    found: list[str] = field(default_factory=list)  # what the check found, recorded in full


def digest(found: list[str]) -> str:
    """A short hash of the exact set of findings, line numbers left out, so an edit that only
    moves a finding within its file does not change it."""
    text = "\n".join(sorted(LINE_REF.sub("", f) for f in found))
    return places.sha256_bytes(text.encode())[:12]


def report(found: list[str], what: str) -> str:
    """One line, or nothing when nothing was found."""
    if not found:
        return ""
    shown = "; ".join(found[:5]) + (f"; +{len(found) - 5} more" if len(found) > 5 else "")
    return f"{what}: {len(found)} finding(s), digest {digest(found)}: {shown}"
