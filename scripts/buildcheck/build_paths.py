"""No shipped file names a folder of the machine that built it.

A path compiled into a binary or a module (a configure prefix, an assertion's file name, a
compiled module's own file name) publishes the builder's home folder and ties the bytes to where
the repository was cloned, so two checkouts would not build the same bytes. The folders looked
for are the checkout and the build user's home folder. A file is read whole; an archive (a zip or
a wheel) is also read member by member, inner archives too, because compression hides a path
from a read of the archive's own bytes.

Standard library only, like every check under `scripts/buildcheck`.
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Iterable
from pathlib import Path

ARCHIVES = (".zip", ".whl")


def folders(checkout: Path, home: Path) -> list[str]:
    """The folders a shipped file must not name: the checkout, and the home folder when it is
    deep enough to be distinctive (`/Users/<name>`, `/home/<name>`). A container's `/root` is a
    part of common strings, and the checkout's own path covers a build there."""
    found = [str(checkout)]
    if len(home.parts) >= 3:
        found.append(str(home))
    return found


def _hits(name: str, data: bytes, needles: list[str]) -> list[str]:
    errors = [
        f"{name} holds {f!r} {data.count(f.encode())} times" for f in needles if f.encode() in data
    ]
    if name.endswith(ARCHIVES):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for member in z.namelist():
                    if not member.endswith("/"):
                        errors += _hits(f"{name}:{member}", z.read(member), needles)
        except zipfile.BadZipFile:
            errors.append(f"{name}: not a readable archive")
    return errors


def errors(path: Path, needles: Iterable[str]) -> list[str]:
    """Each place in the file at `path`, or in a member of it, that names one of `needles`."""
    return _hits(path.name, path.read_bytes(), list(needles))
