"""The packages a program carries, read by wasiverse without starting it."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from wasiverse._process import process, translate_native_error

# The one program whose files carry a package listing: Python's standard-library zip.
LISTED = "python"


@dataclass(frozen=True, slots=True)
class Package:
    """One package a program carries, as `packages("python")` lists it."""

    name: str
    version: str
    imports: tuple[str, ...]

    def __str__(self) -> str:
        if not self.imports:
            return f"{self.name} {self.version}"
        return f"{self.name} {self.version} (import {', '.join(self.imports)})"


def packages(program: str) -> tuple[Package, ...]:
    """List every package the program `program` carries, without starting it.

    Only Python has a package listing: its packages are read from its standard-library zip. Any
    other catalog name raises `NotSupported`, and an unknown one `UnknownProgram`.
    """
    return _packages({"program": program, "store": None, "cache_dir": None})


def _packages(p: Mapping[str, Any]) -> tuple[Package, ...]:
    from wasiverse import _run

    program = p["program"]
    if not isinstance(program, str):
        raise TypeError(
            f'packages() takes a program name, as in packages("{LISTED}"); '
            f"got {type(program).__name__}"
        )
    door = _run.front_door(p)
    try:
        with process().native_call():
            listed = door.packages(program)
    except BaseException as exc:
        raise translate_native_error(exc) from None
    return tuple(Package(name, version, tuple(imports)) for name, version, imports in listed)
