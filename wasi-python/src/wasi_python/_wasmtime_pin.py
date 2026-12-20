"""The range of wasmtime-py this release was built and tested with, and the rule that reads an
installed version against it.

It stands apart from the engine seam, and imports only the standard library, because the error
raised when wasmtime-py cannot load at all must name the range, and the seam, which imports
wasmtime-py at its top, cannot be imported then. A bump edits `PIN` here and the dependency in
`pyproject.toml`, and nothing else spells the range.
"""

from __future__ import annotations

import re

__all__ = ["PIN", "inside"]

PIN = "wasmtime>=51,<52"

_LOW, _HIGH = (int(bound) for bound in re.findall(r"[0-9]+", PIN))


def inside(version: str | None) -> bool:
    """True for a final release, only digits and dots, whose first number is at least the pin's
    lower bound and below its upper one; False for any other version, and for none. A
    pre-release, development, post or local version is outside: reading those as PEP 440 does
    needs a parser this package does not depend on, and an outside verdict costs only a
    warning."""
    if version is None or re.fullmatch(r"[0-9]+(\.[0-9]+)*", version) is None:
        return False
    return _LOW <= int(version.split(".", 1)[0]) < _HIGH
